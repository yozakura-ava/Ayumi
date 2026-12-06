"""Stageb duckdb-direct market source unit tests (card ddc7e36f, HR5 targeted).

Pure-unit: synthetic duckdb + CSV fixtures in tmp paths, NO live database, no
engine process, no docker.  Covers the snapshot torn-guard, checkpoint-replay
provenance, composite window dispatch (frozen-csv / duckdb-snapshot /
composite+seam), the E6-style admission audit classification, gap_ledger
citation, CYCLE_ID precedence (AC4), and the csv fallback justification gate.
"""

import hashlib
import os
import shutil
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

pytest.importorskip("duckdb", reason="requires the engine venv (TEST_SCOPE_PY_PYTEST)")

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "src" / "forex_bot"))

import rsi_cycle_runner_stageb as sb  # noqa: E402

#: The retired hard-coded host placeholder. Assembled from parts so this
#: test file itself stays clean under a repo-wide grep for the literal.
_PLACEHOLDER_LITERAL = "/home/" + "<user>"

UTC = timezone.utc
DAY = timedelta(days=1)
STEP = timedelta(minutes=15)


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------
def _mk_bar_rows(start: datetime, count: int, skip=None):
    """Consecutive M15 datetimes, skipping slots for which skip(dt) is True."""
    out, t = [], start
    while len(out) < count:
        if skip is None or not skip(t):
            out.append(t)
        t += STEP
    return out


def _default_skip(t: datetime) -> bool:
    """Normal FX week: weekend + daily maintenance slots absent."""
    return sb._slot_in_weekend(t) or sb._slot_in_maintenance(t)


#: The full synthetic feed history: deep enough that the frozen CSV starts
#: BEFORE the duckdb fixture head, so composite windows have a real prefix.
FULL_ROWS = _mk_bar_rows(datetime(2026, 10, 26, tzinfo=UTC), 1370, skip=_default_skip)
#: The duckdb fixture holds only the most recent 900 (the DuckDB horizon case).
BAR_ROWS = FULL_ROWS[-900:]


def _price(i: int) -> float:
    return 4000.0 + i * 0.01


@pytest.fixture()
def bar_rows():
    return list(BAR_ROWS)


@pytest.fixture()
def duck_fixture(tmp_path):
    """Synthetic live-DB stand-in: bars + gap_ledger tables, plus a .wal file."""
    import duckdb

    db = tmp_path / "ayumi_market.duckdb"
    con = duckdb.connect(str(db))
    con.execute(
        """CREATE TABLE IF NOT EXISTS bars (
               symbol VARCHAR NOT NULL, timeframe VARCHAR NOT NULL,
               timestamp_utc BIGINT NOT NULL,
               open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE, volume DOUBLE,
               source VARCHAR NOT NULL DEFAULT 'live', quality_flags VARCHAR,
               updated_at TIMESTAMPTZ DEFAULT now(),
               PRIMARY KEY (symbol, timeframe, timestamp_utc))""")
    con.execute(
        """CREATE TABLE IF NOT EXISTS gap_ledger (
               symbol VARCHAR NOT NULL, timeframe VARCHAR NOT NULL,
               gap_start_ts BIGINT NOT NULL, gap_end_ts BIGINT NOT NULL,
               reason VARCHAR NOT NULL, status VARCHAR NOT NULL DEFAULT 'pending',
               detected_at TIMESTAMPTZ DEFAULT now(),
               PRIMARY KEY (symbol, timeframe, gap_start_ts, gap_end_ts))""")
    for t in BAR_ROWS:
        i = FULL_ROWS.index(t)
        px = _price(i)
        con.execute("INSERT INTO bars VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'live', NULL, now())",
                    ["XAUUSD", "M15", int(t.timestamp()), px, px + 1, px - 1, px, 100.0])
    hole_start = datetime(2026, 11, 13, 0, 15, tzinfo=UTC)
    hole_end = datetime(2026, 11, 15, 22, 45, tzinfo=UTC)
    con.execute("INSERT INTO gap_ledger VALUES (?, ?, ?, ?, ?, ?, now())",
                ["XAUUSD", "M15", int(hole_start.timestamp()), int(hole_end.timestamp()),
                 "gap-detected", "partial"])
    con.close()
    return db


@pytest.fixture()
def csv_root(tmp_path):
    """Frozen-CSV stand-in covering the FULL feed history (pre-duckdb + the
    duckdb-covered overlap), with IDENTICAL prices so seams verify."""
    lines = ["Date,Open,High,Low,Close,Volume"]
    for i, t in enumerate(FULL_ROWS):
        px = _price(i)
        lines.append(f"{t.strftime('%Y-%m-%d %H:%M:%S')},{px},{px + 1},{px - 1},{px},100.0")
    (tmp_path / "XAUUSD_M15_full.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return tmp_path


def _market(duck_fixture, csv_root):
    return sb.MarketBars(csv_root=csv_root, live_db=duck_fixture,
                         snapshot_dir=duck_fixture.parent / "mkt-snap")


class _FakeBars:
    """Minimal rows stand-in for the audit (it only reads .time)."""

    def __init__(self, times):
        from backtest.types import Bar
        self.bars = [Bar(time=t, open=1.0, high=1.0, low=1.0, close=1.0,
                         volume=0.0, spread_pips=0.8) for t in times]

    def __iter__(self):
        return iter(self.bars)

    def __len__(self):
        return len(self.bars)

    def __getitem__(self, i):
        return self.bars[i]


# ---------------------------------------------------------------------------
# AC4: cycle id precedence
# ---------------------------------------------------------------------------
def test_resolve_cycle_id_precedence(monkeypatch):
    monkeypatch.delenv("RSI_CYCLE_ID", raising=False)
    assert sb._resolve_cycle_id(None) == (sb.CYCLE_ID_DEFAULT, "default")
    monkeypatch.setenv("RSI_CYCLE_ID", "cycle-via-env")
    assert sb._resolve_cycle_id(None) == ("cycle-via-env", "env")
    assert sb._resolve_cycle_id("cycle-via-cli") == ("cycle-via-cli", "cli")
    monkeypatch.setenv("RSI_CYCLE_ID", "  ")
    assert sb._resolve_cycle_id(None) == (sb.CYCLE_ID_DEFAULT, "default")


# ---------------------------------------------------------------------------
# csv fallback gate (card note 4)
# ---------------------------------------------------------------------------
def test_csv_fallback_requires_justification(tmp_path):
    with pytest.raises(sb.SnapshotError, match="fallback-only"):
        sb.MarketBars(source="csv", csv_justification="")
    m = sb.MarketBars(source="csv", csv_justification="snapshot unusable: <reason>",
                      csv_root=tmp_path)
    assert m.provenance is None and m._con is None


# ---------------------------------------------------------------------------
# snapshot: provenance, torn guard
# ---------------------------------------------------------------------------
def test_snapshot_provenance_and_readonly(duck_fixture, tmp_path):
    prov = sb.snapshot_market_db(live_db=duck_fixture, snapshot_dir=tmp_path / "snap")
    snap_db = Path(prov["snapshot_path"])
    assert snap_db.exists() and prov["checkpointed"] is True
    assert prov["wal_present_at_copy"] is False  # wal-less fixture: the common
    # post-checkpoint case; the WAL-present path is exercised for real on every
    # run against the live engine DB (smoke + AC2 invocation evidence).
    assert prov["snapshot_sha256"] == hashlib.sha256(snap_db.read_bytes()).hexdigest()
    assert prov["torn_snapshot_guard"] == {"attempts_used": 1, "torn": False}
    # the copied .wal must be folded into the snapshot (self-contained artifact)
    assert not Path(str(snap_db) + ".wal").exists()
    import duckdb
    con = duckdb.connect(prov["snapshot_path"], read_only=True)
    assert con.execute("SELECT COUNT(*) FROM bars").fetchone()[0] == len(BAR_ROWS)
    con.close()


def test_snapshot_torn_guard_retries_then_succeeds(duck_fixture, tmp_path):
    """First copy perturbs the live file's mtime -> torn detected -> retry wins."""
    real_copy = shutil.copy2
    state = {"calls": 0}

    def flaky_copy(src, dst, *a, **kw):
        state["calls"] += 1
        real_copy(src, dst, *a, **kw)
        if state["calls"] == 1 and str(src).endswith(".duckdb"):
            st = os.stat(src)  # touch mtime_ns: size unchanged, copy stays valid
            os.utime(src, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))

    prov = sb.snapshot_market_db(live_db=duck_fixture, snapshot_dir=tmp_path / "snap2",
                                 copy_fn=flaky_copy)
    assert state["calls"] == 2  # wal-less fixture: db on attempt 1 + db on attempt 2
    assert prov["torn_snapshot_guard"]["attempts_used"] == 2
    import duckdb
    con = duckdb.connect(prov["snapshot_path"], read_only=True)
    assert con.execute("SELECT COUNT(*) FROM bars").fetchone()[0] == len(BAR_ROWS)
    con.close()


def test_snapshot_torn_guard_fails_loud(duck_fixture, tmp_path):
    real_copy = shutil.copy2

    def always_torn(src, dst, *a, **kw):
        real_copy(src, dst, *a, **kw)
        if str(src).endswith(".duckdb"):
            st = os.stat(src)
            os.utime(src, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))

    with pytest.raises(sb.TornSnapshot, match="kept changing"):
        sb.snapshot_market_db(live_db=duck_fixture, snapshot_dir=tmp_path / "snap3",
                              attempts=3, copy_fn=always_torn)


def test_snapshot_missing_db_fails_loud(tmp_path):
    with pytest.raises(sb.SnapshotError, match="missing"):
        sb.snapshot_market_db(live_db=tmp_path / "nope.duckdb")


# ---------------------------------------------------------------------------
# window dispatch: frozen-csv / duckdb-snapshot / composite+seam
# ---------------------------------------------------------------------------
def test_load_window_csv_fallback_mode(csv_root, bar_rows):
    m = sb.MarketBars(source="csv", csv_root=csv_root,
                      csv_justification="unit-test fallback")
    rows, meta = m.load_window("M15", "2026-10-27", "2026-11-16", cap=50)
    assert meta["source_mode"] == "csv-fallback"
    assert meta["bars_available_in_window"] > meta["bars_used"] == 50
    assert meta["bars_truncated"] is True
    assert rows[-1].time == max(t for t in FULL_ROWS
                                if t < datetime(2026, 11, 16, tzinfo=UTC))
    assert m.csv_sha256 == hashlib.sha256(
        (csv_root / "XAUUSD_M15_full.csv").read_bytes()).hexdigest()


def test_load_window_duckdb_snapshot_mode(duck_fixture, csv_root):
    m = _market(duck_fixture, csv_root)
    horizon = m.horizon_for("M15")
    assert horizon is not None and horizon[2] == len(BAR_ROWS)
    rows, meta = m.load_window("M15", "2026-11-09", "2026-11-14", cap=None)
    assert meta["source_mode"] == "duckdb-snapshot"
    assert meta["bars_used"] == len(rows) > 0
    idx = FULL_ROWS.index(rows[0].time)
    assert rows[0].close == pytest.approx(_price(idx))
    assert meta["seam_check"] is None  # no composite, no seam
    assert rows[0].spread_pips == 0.8  # CSV-parity spread convention


def test_load_window_composite_seam_verified(duck_fixture, csv_root):
    m = _market(duck_fixture, csv_root)
    horizon_min = datetime.fromtimestamp(m.horizon_for("M15")[0], tz=UTC)
    # Spanning window: starts before the duck head, ends after it. The CSV and
    # duck fixtures carry IDENTICAL overlapping bars -> seam must verify.
    start = (horizon_min - DAY).date().isoformat()
    end = (horizon_min + DAY).date().isoformat()
    rows, meta = m.load_window("M15", start, end, cap=None)
    assert meta["source_mode"] == "composite"
    assert meta["seam_check"]["overlap_bars_checked"] > 0
    assert meta["seam_check"]["verified"] is True
    assert meta["seam_check"]["mismatch_count"] == 0
    # merged rows strictly ascending, no duplicate timestamps
    ts = [r.time for r in rows]
    assert ts == sorted(ts) and len(set(ts)) == len(ts)
    # the prefix really reaches before the horizon (composite, not duckdb-only)
    assert ts[0] < horizon_min


def test_load_window_composite_seam_mismatch_fails_loud(duck_fixture, tmp_path):
    bad = tmp_path / "XAUUSD_M15_full.csv"
    lines = ["Date,Open,High,Low,Close,Volume"]
    for i, t in enumerate(FULL_ROWS):
        px = 9999.0 + i  # deliberately different from the duck fixture
        lines.append(f"{t.strftime('%Y-%m-%d %H:%M:%S')},{px},{px + 1},{px - 1},{px},100.0")
    bad.write_text("\n".join(lines) + "\n", encoding="utf-8")
    m = sb.MarketBars(csv_root=tmp_path, live_db=duck_fixture,
                      snapshot_dir=tmp_path / "snap-bad")
    horizon_min = datetime.fromtimestamp(m.horizon_for("M15")[0], tz=UTC)
    start = (horizon_min - DAY).date().isoformat()
    end = (horizon_min + DAY).date().isoformat()
    with pytest.raises(sb.SnapshotError, match="seam verification FAILED"):
        m.load_window("M15", start, end, cap=None)


def test_load_window_empty_window_fails_loud(duck_fixture, csv_root):
    m = _market(duck_fixture, csv_root)
    with pytest.raises(ValueError, match="no XAUUSD M15 bars"):
        m.load_window("M15", "2027-01-01", "2027-01-02", cap=None)


def test_load_window_missing_timeframe_falls_to_frozen_csv(duck_fixture, csv_root):
    # no H1 table rows in the fixture and no H1 csv in the root: horizon None
    # -> frozen-csv disclosure path; give it an H1 csv so the read succeeds.
    (csv_root / "XAUUSD_H1_full.csv").write_text(
        "Date,Open,High,Low,Close,Volume\n"
        "2026-11-09 00:00:00,4000,4001,3999,4000.5,10\n", encoding="utf-8")
    m = _market(duck_fixture, csv_root)
    assert m.horizon_for("H1") is None
    rows, meta = m.load_window("H1", "2026-11-09", "2026-11-10", cap=None)
    assert meta["source_mode"] == "frozen-csv"
    assert "no bars for this symbol/timeframe" in meta["source_note"]
    assert len(rows) == 1


# ---------------------------------------------------------------------------
# E6-style admission audit
# ---------------------------------------------------------------------------
def test_admission_audit_weekend_maintenance_classification(bar_rows):
    now = bar_rows[-1] + STEP
    rep = sb.admission_audit(_FakeBars(bar_rows), "2026-10-26", "2026-11-16", now=now)
    mc = rep["missing_slot_classification"]
    assert mc.get("weekend_closure", 0) > 0
    assert mc.get("daily_maintenance", 0) > 0
    assert mc.get("unexpected_intraday", 0) == 0
    assert mc.get("unexpected_extended", 0) == 0
    assert rep["unexpected_gaps"] == []
    assert rep["freshness"]["fresh_within_gate"] is True
    assert rep["bars_loaded"] == len(bar_rows)


def test_admission_audit_extended_gap_cited(bar_rows):
    """The Nov-13-class hole: a multi-day gap spanning Fri daytime.

    With the fixture's clean week, drop all bars from Thu 20:45 through Sun
    23:00.  Friday daytime slots are NOT weekend under the closure model and
    the span exceeds the short-span bound -> unexpected_extended, cited
    loudly (card ddc7e36f: cite the hole, never paper it over).
    """
    hole_from = datetime(2026, 11, 12, 20, 45, tzinfo=UTC)
    hole_to = datetime(2026, 11, 15, 23, 0, tzinfo=UTC)
    rows = [t for t in bar_rows if not (hole_from <= t <= hole_to)]
    rep = sb.admission_audit(_FakeBars(rows), "2026-11-02", "2026-11-16",
                             now=rows[-1] + STEP)
    mc = rep["missing_slot_classification"]
    assert 80 <= mc.get("unexpected_extended", 0) <= 90  # Thu 23:00-23:45 + Fri daytime
    g = rep["unexpected_gaps"]
    assert len(g) == 1 and g[0]["class"] == "unexpected_extended"
    assert g[0]["after_utc"].startswith("2026-11-12T20:30")
    assert g[0]["first_unexpected_utc"].startswith("2026-11-12T20:45")


def test_admission_audit_short_gap_intraday(bar_rows):
    """A short (<12 slot) gap on a normal-date context -> unexpected_intraday."""
    drop = {datetime(2026, 11, 4, 15, 0, tzinfo=UTC) + k * STEP for k in range(6)}
    rows = [t for t in bar_rows if t not in drop]
    rep = sb.admission_audit(_FakeBars(rows), "2026-11-02", "2026-11-16",
                             now=rows[-1] + STEP)
    mc = rep["missing_slot_classification"]
    assert mc.get("unexpected_intraday", 0) == 6
    assert len(rep["unexpected_gaps"]) == 1
    assert rep["unexpected_gaps"][0]["class"] == "unexpected_intraday"


def test_admission_audit_freshness_gate(bar_rows):
    fresh = sb.admission_audit(_FakeBars(bar_rows), "2026-11-02", "2026-11-16",
                               now=bar_rows[-1] + timedelta(hours=1))
    stale = sb.admission_audit(_FakeBars(bar_rows), "2026-11-02", "2026-11-16",
                               now=bar_rows[-1] + timedelta(hours=49))
    assert fresh["freshness"]["fresh_within_gate"] is True
    assert stale["freshness"]["fresh_within_gate"] is False
    assert stale["freshness"]["gate_hours"] == sb.FRESHNESS_MAX_AGE_H


def test_admission_audit_gap_ledger_citation(duck_fixture, csv_root, bar_rows):
    m = _market(duck_fixture, csv_root)
    rep = sb.admission_audit(_FakeBars(bar_rows), "2026-11-02", "2026-11-16", market=m)
    assert rep["gap_ledger_rows"], "fixture ledger row must surface"
    hole = rep["known_holes_cited"][0]
    assert hole["status"] == "partial" and hole["reason"] == "gap-detected"
    assert hole["gap_start_utc"].startswith("2026-11-13T00:15")


# ---------------------------------------------------------------------------
# card 4bdde205 item 5: zero-overlap spanning seam fails loud (rin M1)
# ---------------------------------------------------------------------------
def test_load_window_zero_overlap_seam_fails_loud(duck_fixture, tmp_path):
    """Spanning window whose CSV has NO bars inside the duckdb-covered
    region: previously disclosed-not-raised (the seam dict merely said
    "zero-overlap seams are NOT verified"); rin M1 on ddc7e36f retired
    that — the seam now raises SnapshotError (latent guard)."""
    lines = ["Date,Open,High,Low,Close,Volume"]
    duck_head = BAR_ROWS[0]
    for i, t in enumerate(FULL_ROWS):
        if t >= duck_head:
            break  # strictly pre-horizon CSV -> zero seam overlap
        px = _price(i)
        lines.append(f"{t.strftime('%Y-%m-%d %H:%M:%S')},{px},{px + 1},{px - 1},{px},100.0")
    (tmp_path / "XAUUSD_M15_full.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")
    m = sb.MarketBars(csv_root=tmp_path, live_db=duck_fixture,
                      snapshot_dir=tmp_path / "snap-zero")
    horizon_min = datetime.fromtimestamp(m.horizon_for("M15")[0], tz=UTC)
    start = (horizon_min - DAY).date().isoformat()
    end = (horizon_min + DAY).date().isoformat()
    with pytest.raises(sb.SnapshotError, match="zero-overlap spanning seam"):
        m.load_window("M15", start, end, cap=None)


# ---------------------------------------------------------------------------
# card 4bdde205 item 6: stale-WAL discard + recopy on torn retry (L1)
# ---------------------------------------------------------------------------
def test_snapshot_torn_retry_discards_stale_wal_copy(duck_fixture, tmp_path):
    """Attempt 1 copies a live WAL and is torn (db mtime perturbed AND the
    live WAL vanishes right after its copy -> wal_gone). By attempt 2 the
    live WAL is gone, so nothing re-copies it — the previous attempt's WAL
    copy must be DISCARDED before the retry, or the open+replay would fold
    a stale WAL into the fresh snapshot."""
    real_copy = shutil.copy2
    live_wal = Path(str(duck_fixture) + ".wal")
    live_wal.write_bytes(b"stale-wal-bytes\n")  # attempt 1: WAL exists live
    snap_wal_at_db_copy: list[bool] = []
    state = {"calls": 0}

    def torn_then_wal_gone(src, dst, *a, **kw):
        state["calls"] += 1
        if str(src).endswith(".duckdb"):
            # spy: does the snapshot dir still hold a WAL when the db is
            # (re)copied? attempt 2 must start WAL-free.
            snap_wal_at_db_copy.append((dst.parent / live_wal.name).exists())
        real_copy(src, dst, *a, **kw)
        if state["calls"] == 1 and str(src).endswith(".duckdb"):
            st = os.stat(src)  # tear attempt 1 via the db file
            os.utime(src, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
        elif state["calls"] == 2 and str(src).endswith(".wal"):
            live_wal.unlink()  # attempt 1 WAL copy: live WAL vanishes -> wal_gone

    prov = sb.snapshot_market_db(live_db=duck_fixture, snapshot_dir=tmp_path / "snap-wal",
                                 copy_fn=torn_then_wal_gone)
    assert state["calls"] == 3  # attempt 1: db+wal; attempt 2: db only (live WAL gone)
    assert snap_wal_at_db_copy[0] is False   # attempt 1 starts clean
    assert snap_wal_at_db_copy[-1] is False  # attempt 2: stale copy was discarded
    assert prov["torn_snapshot_guard"]["attempts_used"] == 2
    assert prov["torn_snapshot_guard"]["torn"] is False
    assert not Path(str(prov["snapshot_path"]) + ".wal").exists()
    import duckdb
    con = duckdb.connect(prov["snapshot_path"], read_only=True)
    assert con.execute("SELECT COUNT(*) FROM bars").fetchone()[0] == len(BAR_ROWS)
    con.close()


# ---------------------------------------------------------------------------
# live-DB resolution (card 9ba42092): no hard-coded host placeholder
# ---------------------------------------------------------------------------
def test_resolve_live_db_prefers_env(monkeypatch, tmp_path):
    """AYUMI_MARKET_DB wins over the repo-local DB."""
    env_db = tmp_path / "env.duckdb"
    env_db.write_bytes(b"x")
    repo = tmp_path / "repo"
    (repo / "data").mkdir(parents=True)
    (repo / "data" / "ayumi_market.duckdb").write_bytes(b"y")
    monkeypatch.setenv("AYUMI_MARKET_DB", str(env_db))
    assert sb._resolve_live_db(repo_root=repo) == env_db


def test_resolve_live_db_falls_back_to_repo_local(monkeypatch, tmp_path):
    """Without the env var the repo-local data/ayumi_market.duckdb is used."""
    monkeypatch.delenv("AYUMI_MARKET_DB", raising=False)
    repo = tmp_path / "repo"
    (repo / "data").mkdir(parents=True)
    local = repo / "data" / "ayumi_market.duckdb"
    local.write_bytes(b"y")
    assert sb._resolve_live_db(repo_root=repo) == local


def test_resolve_live_db_missing_names_every_path_tried(monkeypatch, tmp_path):
    """The failure message names the env path AND the repo-local path."""
    env_db = tmp_path / "env.duckdb"  # does NOT exist
    monkeypatch.setenv("AYUMI_MARKET_DB", str(env_db))
    repo = tmp_path / "repo"
    (repo / "data").mkdir(parents=True)
    with pytest.raises(sb.SnapshotError) as exc:
        sb._resolve_live_db(repo_root=repo)
    msg = str(exc.value)
    assert str(env_db) in msg
    assert str(repo / "data" / "ayumi_market.duckdb") in msg
    assert "missing" in msg


def test_resolve_live_db_is_deterministic(monkeypatch, tmp_path):
    """Same input twice -> identical resolved path (no clock/cwd dependence)."""
    monkeypatch.delenv("AYUMI_MARKET_DB", raising=False)
    repo = tmp_path / "repo"
    (repo / "data").mkdir(parents=True)
    local = repo / "data" / "ayumi_market.duckdb"
    local.write_bytes(b"y")
    first = sb._resolve_live_db(repo_root=repo)
    second = sb._resolve_live_db(repo_root=repo)
    assert first == second == local


def test_stageb_module_has_no_home_user_placeholder_literal():
    """AC: the placeholder literal is gone from the runner source."""
    src = (REPO / "scripts" / "rsi_cycle_runner_stageb.py").read_text(encoding="utf-8")
    assert _PLACEHOLDER_LITERAL not in src
    assert "LIVE_DB_DEFAULT" not in src


def test_snapshot_market_db_resolves_env_when_no_live_db_arg(monkeypatch, duck_fixture,
                                                             tmp_path):
    """AC2: with NO live_db argument the runner resolves the DB itself
    (AYUMI_MARKET_DB first) -- the path the factory exporter uses."""
    monkeypatch.setenv("AYUMI_MARKET_DB", str(duck_fixture))
    prov = sb.snapshot_market_db(snapshot_dir=tmp_path / "snap-env")
    assert Path(prov["live_db_path"]) == duck_fixture
    assert Path(prov["snapshot_path"]).exists()


def test_export_h1_factory_uses_the_shared_resolution():
    """AC2: scripts/factory/export_h1_from_snapshot.py keeps working with no
    live_db argument -- it imports the stageb resolver and no longer names the
    retired LIVE_DB_DEFAULT placeholder."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "export_h1_factory", REPO / "scripts" / "factory" / "export_h1_from_snapshot.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.snapshot_market_db is sb.snapshot_market_db
    src = (REPO / "scripts" / "factory" / "export_h1_from_snapshot.py").read_text(
        encoding="utf-8")
    assert "LIVE_DB_DEFAULT" not in src
    assert _PLACEHOLDER_LITERAL not in src
