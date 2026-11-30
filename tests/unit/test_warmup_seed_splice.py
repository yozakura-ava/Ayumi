"""Card 032fd09e — warmup seeding splice/dedupe/env-gate contract tests (m1).

Contract under test (``adapters.ctrader.warmup_seed``, built in m2):

- env gate ``AYUMI_WARMUP_SEED``: unset/falsy -> exact current behavior
  (zero reads, zero logs, ``engine._bars`` untouched); unparseable -> loud
  ERROR log + live-warmup fallback (still zero state mutation).
- snapshot reader is copy-then-read over a SYNTHETIC duckdb fixture only —
  these tests NEVER open the real ayumi_market.duckdb; newest-last ordering,
  timeframe filter.
- seed prep: dedupe by timestamp, drop bars at/after the current tf period
  start (forming period belongs to live), startup parity
  ``seed_last_ts == period_start - interval`` with tolerance exactly one
  interval; any gap -> honest abort, zero state mutation, no partial seeding.
- splice hygiene: seeded bars + first live completed bar form a contiguous,
  duplicate-free series identical to the same bars fed fully live (same
  eval inputs).

Row shapes: *store rows* are the 10-col bars-table tuples the synthetic
fixture inserts; *seed rows* are the ``(ts, o, h, l, c, v)`` 6-tuples the
reader returns and ``prepare_seed_rows`` consumes.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import duckdb
import pytest
from adapters.ctrader.forward_test_engine import ForwardTestConfig, ForwardTestEngine
from adapters.ctrader import warmup_seed
from backtest.engine import Bar

ENV = {"AYUMI_WARMUP_SEED": "1"}
NOW = datetime(2026, 11, 20, 13, 50, 0, tzinfo=timezone.utc)
CPS_M5 = int(NOW.timestamp()) // 300 * 300  # 13:50:00Z epoch
INTERVAL_M5 = 300


def ts_of(hh, mm):
    return int(datetime(2026, 11, 20, hh, mm, tzinfo=timezone.utc).timestamp())


def make_bar(time, open_, high, low, close, volume):
    return Bar(time=time, open=open_, high=high, low=low, close=close, volume=volume)


def m5_seed_rows(minutes, open_=1.0, volume=7.5):
    """(ts, o, h, l, c, v) rows the reader/seed-prep consume."""
    return [
        (ts_of(hh, mm), open_, open_ + 1.0, open_ - 1.0, open_ + 0.25, volume)
        for hh, mm in minutes
    ]


def m5_store_rows(symbol, minutes, open_=1.0, volume=7.5):
    """10-col synthetic bars-table rows."""
    return [
        (
            symbol,
            "M5",
            ts_of(hh, mm),
            open_,
            open_ + 1.0,
            open_ - 1.0,
            open_ + 0.25,
            volume,
            "live",
            None,
        )
        for hh, mm in minutes
    ]


def tf_store_row(symbol, label, ts, o=1.0, h=1.2, l=0.8, c=1.1, v=4.0):
    return (symbol, label, ts, o, h, l, c, v, "live", None)


def write_store(path, rows):
    """Synthetic duckdb fixture shaped like market_duckdb_writer's bars table."""
    con = duckdb.connect(str(path))
    con.execute(
        "CREATE TABLE bars ("
        "symbol VARCHAR, timeframe VARCHAR, timestamp_utc BIGINT, "
        "open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE, volume DOUBLE, "
        "source VARCHAR, quality_flags VARCHAR, updated_at TIMESTAMPTZ)"
    )
    con.executemany(
        "INSERT INTO bars VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, now())", rows
    )
    con.close()
    return str(path)


def make_engine(symbols, strategy_timeframes, tmp_path):
    """Engine fixture mirroring tests/unit/adapters/ctrader conventions."""
    with (
        patch.object(ForwardTestEngine, "_build_live_credentials", return_value=None),
        patch.object(ForwardTestEngine, "_enforce_remediation_gate", return_value=None),
    ):
        cfg = ForwardTestConfig(
            symbol=symbols[0],
            symbols=list(symbols),
            bar_period_minutes=5,
            min_bars_for_evaluation=50,
            log_dir=str(tmp_path),
            strategy_timeframes=dict(strategy_timeframes),
        )
        strategies = []
        for name, tf in strategy_timeframes.items():
            stg = MagicMock()
            stg.name = name
            stg.timeframe_minutes = tf
            strategies.append(stg)
        return ForwardTestEngine(config=cfg, strategies=strategies)


@pytest.fixture
def engine_m5(tmp_path):
    return make_engine(["EURUSD"], {"Killzone Momentum": 5}, tmp_path)


@pytest.fixture
def forbid_snapshot_copy(monkeypatch):
    """Any snapshot copy attempt in gate-inert paths fails the test loudly."""

    def _boom(src, dst):
        raise AssertionError(f"snapshot copy attempted on {src!r}")

    monkeypatch.setattr(warmup_seed.shutil, "copy2", _boom)


# ---------------------------------------------------------------- env gate


class TestEnvGate:
    def test_unset_is_inert(self, engine_m5, tmp_path, forbid_snapshot_copy, caplog):
        """AYUMI_WARMUP_SEED unset -> exact current behavior: no reads, no
        logs, no state mutation."""
        db_path = write_store(tmp_path / "store.duckdb", m5_store_rows("EURUSD", [[13, 40], [13, 45]]))
        with caplog.at_level(logging.DEBUG, logger="ayumi.warmup_seed"):
            result = warmup_seed.try_seed_engine(engine_m5, db_path=db_path)
        assert result is False
        assert engine_m5._bars == {}
        assert [r for r in caplog.records if r.name == "ayumi.warmup_seed"] == []

    def test_falsy_value_is_inert(self, engine_m5, tmp_path, forbid_snapshot_copy, caplog):
        db_path = write_store(tmp_path / "store.duckdb", m5_store_rows("EURUSD", [[13, 40], [13, 45]]))
        with caplog.at_level(logging.DEBUG, logger="ayumi.warmup_seed"):
            result = warmup_seed.try_seed_engine(
                engine_m5, env={"AYUMI_WARMUP_SEED": "0"}, db_path=db_path
            )
        assert result is False
        assert engine_m5._bars == {}
        assert [r for r in caplog.records if r.name == "ayumi.warmup_seed"] == []

    def test_unparseable_value_loud_error_and_fallback(
        self, engine_m5, tmp_path, forbid_snapshot_copy, caplog
    ):
        db_path = write_store(tmp_path / "store.duckdb", m5_store_rows("EURUSD", [[13, 40], [13, 45]]))
        with caplog.at_level(logging.DEBUG, logger="ayumi.warmup_seed"):
            result = warmup_seed.try_seed_engine(
                engine_m5, env={"AYUMI_WARMUP_SEED": "banana"}, db_path=db_path
            )
        assert result is False
        assert engine_m5._bars == {}
        errors = [
            r
            for r in caplog.records
            if r.name == "ayumi.warmup_seed" and r.levelno == logging.ERROR
        ]
        assert errors, "unparseable gate value must log a loud ERROR"
        assert any("AYUMI_WARMUP_SEED" in r.getMessage() for r in errors)


# ----------------------------------------------------------- snapshot reader


class TestSnapshotReader:
    def test_newest_last_ordering_and_timeframe_filter(self, tmp_path):
        rows = (
            m5_store_rows("EURUSD", [[13, 30], [13, 20], [13, 40]])  # deliberately unsorted
            + m5_store_rows("GBPUSD", [[13, 30], [13, 40]])
            + [tf_store_row("EURUSD", "M30", ts_of(13, 0))]
        )
        db_path = write_store(tmp_path / "store.duckdb", rows)

        out = warmup_seed.read_snapshot_bars(
            db_path, symbols=["EURUSD"], timeframe_labels=["M5"]
        )

        assert set(out) == {("EURUSD", "M5")}, "timeframe/symbol filter must exclude the rest"
        stamps = [r[0] for r in out[("EURUSD", "M5")]]
        assert stamps == sorted(stamps), "rows must come back newest-last"
        assert stamps[-1] == ts_of(13, 40)
        assert all(len(r) == 6 for r in out[("EURUSD", "M5")])

    def test_missing_db_file_is_a_loud_snapshot_error(self, tmp_path):
        with pytest.raises(warmup_seed.SnapshotReadError):
            warmup_seed.read_snapshot_bars(
                str(tmp_path / "nope.duckdb"), symbols=["EURUSD"], timeframe_labels=["M5"]
            )

    def test_wal_pending_rows_are_visible_after_copy(self, tmp_path):
        """Rows still WAL-pended by an unclean writer exit (crash/OOM = no
        clean-close checkpoint) must ride along in the snapshot copy — the
        live writer WAL-pends everything since its last checkpoint, so a
        db-only copy reads a frozen tail."""
        db_path = write_store(tmp_path / "store.duckdb", m5_store_rows("EURUSD", [[13, 30], [13, 40]]))
        assert not os.path.exists(db_path + ".wal"), "clean close must not leave a WAL"

        # Child inserts newer rows then dies without cleanup — the unclean
        # exit leaves the rows in the WAL, mirroring the production OOM kill.
        child = """
import duckdb, os, sys
con = duckdb.connect(sys.argv[1])
con.executemany(
    "INSERT INTO bars VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, now())",
    [
        ("EURUSD", "M5", %d, 1.0, 1.5, 0.5, 1.1, 8.0, "live", None),
        ("EURUSD", "M5", %d, 1.1, 1.6, 0.6, 1.2, 9.0, "live", None),
    ],
)
os._exit(1)
""" % (ts_of(13, 50), ts_of(13, 55))
        proc = subprocess.run(
            [sys.executable, "-c", child, db_path], capture_output=True, text=True
        )
        assert proc.returncode == 1, f"child must die uncleanly: {proc.stderr}"
        assert os.path.exists(db_path + ".wal"), (
            "unclean child exit must leave a WAL — test precondition broken"
        )

        out = warmup_seed.read_snapshot_bars(
            db_path, symbols=["EURUSD"], timeframe_labels=["M5"]
        )

        stamps = [r[0] for r in out[("EURUSD", "M5")]]
        assert stamps == [ts_of(13, 30), ts_of(13, 40), ts_of(13, 50), ts_of(13, 55)], (
            "WAL-pended rows must be visible through the copied snapshot"
        )
        assert out[("EURUSD", "M5")][-1][4] == 1.2, "newest WAL row's close must be exact"

    def test_absent_wal_leaves_read_unchanged(self, tmp_path):
        """Guard: a db with NO companion .wal reads exactly as before the
        WAL-copy branch existed."""
        db_path = write_store(tmp_path / "store.duckdb", m5_store_rows("EURUSD", [[13, 40], [13, 45]]))
        assert not os.path.exists(db_path + ".wal"), "fixture must have no WAL"

        out = warmup_seed.read_snapshot_bars(
            db_path, symbols=["EURUSD"], timeframe_labels=["M5"]
        )

        stamps = [r[0] for r in out[("EURUSD", "M5")]]
        assert stamps == [ts_of(13, 40), ts_of(13, 45)], "base rows only, unchanged"


# ------------------------------------------------------- seed prep pipeline


class TestSeedPrep:
    def test_duplicate_timestamps_deduped(self):
        base = m5_seed_rows([[13, 30], [13, 35], [13, 40], [13, 45]])
        dup = (ts_of(13, 35), 1.0, 1.5, 0.5, 9.99, 1.0)  # same ts, different close
        prep = warmup_seed.prepare_seed_rows(base + [dup], period_minutes=5, now=NOW)
        stamps = [r[0] for r in prep.rows]
        assert len(stamps) == len(set(stamps)) == 4, "duplicate ts must collapse"
        assert stamps == sorted(stamps)
        assert prep.deduped == 1

    def test_forming_and_future_period_bars_dropped(self):
        rows = m5_seed_rows([[13, 40], [13, 45], [13, 50], [13, 55]])
        prep = warmup_seed.prepare_seed_rows(rows, period_minutes=5, now=NOW)
        stamps = [r[0] for r in prep.rows]
        assert stamps == [ts_of(13, 40), ts_of(13, 45)], (
            "bars at/after the current period start belong to live"
        )
        assert prep.dropped_forming == 2
        assert prep.last_ts == ts_of(13, 45)

    def test_parity_pass_exact_last_bar(self):
        prep = warmup_seed.prepare_seed_rows(
            m5_seed_rows([[13, 20], [13, 45]]), period_minutes=5, now=NOW
        )
        assert prep.last_ts == CPS_M5 - INTERVAL_M5

    def test_parity_tolerance_edge_one_period_behind_passes(self):
        # tolerance is EXACTLY one interval: a single quiet period between the
        # snapshot tail and the current period start still splices cleanly.
        rows = m5_seed_rows([[13, 30], [13, 40]])  # last = period_start - 2*interval
        prep = warmup_seed.prepare_seed_rows(rows, period_minutes=5, now=NOW)
        assert prep.last_ts == ts_of(13, 40)

    def test_parity_gap_raises(self):
        # last completed snapshot bar sits THREE periods back -> gap 600s,
        # twice the one-interval tolerance
        rows = m5_seed_rows([[13, 30], [13, 35]])
        with pytest.raises(warmup_seed.ParityError):
            warmup_seed.prepare_seed_rows(rows, period_minutes=5, now=NOW)

    def test_xauusd_session_break_tolerance_is_symbol_specific(self):
        # At 23:02Z the XAUUSD tail can still be inside its 21:00-22:00Z
        # daily break, so a 21:55Z tail must not abort warmup.  The same
        # timestamp is stale for a continuously-traded FX symbol — checked
        # on a WEDNESDAY, because after card cbdfbcad a Friday-evening tail
        # legitimately seeds across the 22:00Z weekend-close seam.
        wed = datetime(2026, 11, 18, 23, 2, tzinfo=timezone.utc)
        rows = [(ts_of(21, 55) - 2 * 86400, 1.0, 2.0, 0.0, 1.25, 7.5)]  # Wed 21:55
        prep = warmup_seed.prepare_seed_rows(
            rows, period_minutes=5, now=wed, symbol="XAUUSD"
        )
        wed_last = ts_of(21, 55) - 2 * 86400
        prep = warmup_seed.prepare_seed_rows(
            [(wed_last, 1.0, 2.0, 0.0, 1.25, 7.5)], period_minutes=5, now=wed, symbol="XAUUSD"
        )
        assert prep.last_ts == wed_last
        with pytest.raises(warmup_seed.ParityError):
            warmup_seed.prepare_seed_rows(
                rows, period_minutes=5, now=wed, symbol="EURUSD"
            )

    @pytest.mark.parametrize(
        ("last_hm", "expected_hm", "allowance"),
        [
            ((20, 55), (21, 55), 3600),  # gap ends inside the break
            ((18, 55), (19, 55), 0),  # entirely before the break
            ((22, 0), (22, 55), 0),  # entirely after the half-open boundary
            ((21, 5), (22, 50), 3600),  # spans the whole break
        ],
    )
    def test_xauusd_session_break_allowance_uses_gap_interval_overlap(
        self, last_hm, expected_hm, allowance
    ):
        assert warmup_seed._session_break_allowance(
            "XAUUSD", last_ts=ts_of(*last_hm), expected_last=ts_of(*expected_hm)
        ) == allowance

    def test_xauusd_gap_beyond_break_still_fails_closed(self):
        # Wednesday: no closure seam involved, so a break-plus gap beyond
        # the allowance still fails closed. (Post-cbdfbcad a Friday-evening
        # version of this gap legitimately seeds across the weekend seam.)
        now = datetime(2026, 11, 18, 23, 2, tzinfo=timezone.utc)
        rows = [(ts_of(20, 55) - 2 * 86400, 1.0, 2.0, 0.0, 1.25, 7.5)]  # Wed 20:55
        with pytest.raises(warmup_seed.ParityError):
            warmup_seed.prepare_seed_rows(
                rows, period_minutes=5, now=now, symbol="XAUUSD"
            )

    def test_weekend_stale_gap_raises(self):
        stale = int((NOW - timedelta(days=3)).timestamp()) // 300 * 300
        rows = [(stale, 1.0, 1.1, 0.9, 1.05, 1.0)]
        with pytest.raises(warmup_seed.ParityError):
            warmup_seed.prepare_seed_rows(rows, period_minutes=5, now=NOW)

    def test_empty_after_forming_drop_raises(self):
        rows = m5_seed_rows([[13, 50]])  # only a forming bar
        with pytest.raises(warmup_seed.ParityError):
            warmup_seed.prepare_seed_rows(rows, period_minutes=5, now=NOW)

    def test_misaligned_timestamp_raises(self):
        rows = [(ts_of(13, 45) + 37, 1.0, 1.1, 0.9, 1.05, 1.0)]  # off the M5 grid
        with pytest.raises(warmup_seed.ParityError):
            warmup_seed.prepare_seed_rows(rows, period_minutes=5, now=NOW)


# ------------------------------------------------------ engine splice path


class TestEngineSplice:
    def test_parity_pass_seeds_and_splices_first_live_bar(self, engine_m5, tmp_path, caplog):
        db_path = write_store(
            tmp_path / "store.duckdb",
            m5_store_rows("EURUSD", [[13, 25], [13, 30], [13, 35], [13, 40], [13, 45]]),
        )
        with caplog.at_level(logging.INFO, logger="ayumi.warmup_seed"):
            result = warmup_seed.try_seed_engine(engine_m5, now=NOW, env=ENV, db_path=db_path)
        assert result is True
        key = engine_m5._bar_key("EURUSD", 5)
        seeded = engine_m5._bars[key]
        assert len(seeded) == 5
        assert seeded[-1].time == datetime.fromtimestamp(ts_of(13, 45), tz=timezone.utc)
        assert all(b.time.tzinfo is not None for b in seeded), "bars must be tz-aware UTC"

        seeded_line = (
            f"Seeded 5 bars for EURUSD M5 (source=duckdb-snapshot, parity=ok, "
            f"last_ts={seeded[-1].time.isoformat()})"
        )
        assert any(r.getMessage() == seeded_line for r in caplog.records), [
            r.getMessage() for r in caplog.records
        ]

        # First live completed bar after seeding: contiguous splice, no gap/dup.
        live_bar = make_bar(
            datetime.fromtimestamp(CPS_M5, tz=timezone.utc), 1.1, 2.1, 0.1, 1.35, 3.0
        )
        engine_m5._store_bar(key, live_bar)
        stamps = [int(b.time.timestamp()) for b in engine_m5._bars[key]]
        assert stamps == sorted(set(stamps)), "no duplicates, strictly ascending"
        assert stamps[-1] == CPS_M5
        assert all(b - a == INTERVAL_M5 for a, b in zip(stamps, stamps[1:])), (
            "seed+live must be gap-free at one interval spacing"
        )

    def test_parity_gap_aborts_with_zero_state_mutation(self, engine_m5, tmp_path, caplog):
        # last = cps - 3 intervals -> gap 600s, beyond the one-interval tolerance
        db_path = write_store(
            tmp_path / "store.duckdb",
            m5_store_rows("EURUSD", [[13, 25], [13, 30], [13, 35]]),
        )
        engine_m5.preload_bars = MagicMock(wraps=engine_m5.preload_bars)
        with caplog.at_level(logging.DEBUG, logger="ayumi.warmup_seed"):
            result = warmup_seed.try_seed_engine(engine_m5, now=NOW, env=ENV, db_path=db_path)
        assert result is False
        assert engine_m5._bars == {}, "failed parity must leave self._bars untouched"
        engine_m5.preload_bars.assert_not_called()
        errors = [
            r
            for r in caplog.records
            if r.name == "ayumi.warmup_seed" and r.levelno >= logging.ERROR
        ]
        assert errors, "parity failure must log loudly"
        assert any("parity" in r.getMessage().lower() for r in errors)

    def test_missing_required_symbol_data_aborts(self, tmp_path, caplog):
        engine = make_engine(["EURUSD", "XAUUSD"], {"Killzone Momentum": 5}, tmp_path)
        db_path = write_store(tmp_path / "store.duckdb", m5_store_rows("EURUSD", [[13, 40], [13, 45]]))
        with caplog.at_level(logging.DEBUG, logger="ayumi.warmup_seed"):
            result = warmup_seed.try_seed_engine(engine, now=NOW, env=ENV, db_path=db_path)
        assert result is False
        assert engine._bars == {}, "no partial seeding when a required key has no data"
        assert any(
            r.name == "ayumi.warmup_seed" and r.levelno >= logging.ERROR
            for r in caplog.records
        )

    def test_multi_timeframe_seeding_covers_required_tfs(self, tmp_path):
        engine = make_engine(["EURUSD"], {"Killzone Momentum": 5, "HTF Grid": 15}, tmp_path)
        m5 = m5_store_rows("EURUSD", [[13, 40], [13, 45]])
        m15 = [
            tf_store_row("EURUSD", "M15", ts_of(hh, mm))
            for hh, mm in ([13, 0], [13, 15], [13, 30])
        ] + [
            # cps(M15) at now=13:50 is 13:45 -> forming, must be dropped
            tf_store_row("EURUSD", "M15", ts_of(13, 45))
        ]
        db_path = write_store(tmp_path / "store.duckdb", m5 + m15)
        result = warmup_seed.try_seed_engine(engine, now=NOW, env=ENV, db_path=db_path)
        assert result is True
        assert len(engine._bars[engine._bar_key("EURUSD", 5)]) == 2
        key15 = engine._bar_key("EURUSD", 15)
        seeded15 = engine._bars[key15]
        assert [int(b.time.timestamp()) for b in seeded15] == [
            ts_of(13, 0),
            ts_of(13, 15),
            ts_of(13, 30),
        ]
        assert engine._current_bar.get(key15) is None, "forming period never seeded"

    def test_snapshot_reader_failure_falls_back_without_mutation(
        self, engine_m5, tmp_path, caplog
    ):
        engine_m5.preload_bars = MagicMock(wraps=engine_m5.preload_bars)
        with caplog.at_level(logging.DEBUG, logger="ayumi.warmup_seed"):
            result = warmup_seed.try_seed_engine(
                engine_m5, now=NOW, env=ENV, db_path=str(tmp_path / "absent.duckdb")
            )
        assert result is False
        assert engine_m5._bars == {}
        engine_m5.preload_bars.assert_not_called()
        assert any(
            r.name == "ayumi.warmup_seed" and r.levelno >= logging.ERROR
            for r in caplog.records
        )


class TestSeriesIdentity:
    def test_seed_plus_live_matches_fully_live_eval_inputs(self, tmp_path):
        """Same bars -> same eval inputs: an engine warmed by seed+live
        completed bars must hold the identical series as a fully-live engine
        fed the same bars one by one."""
        seeded_engine = make_engine(["EURUSD"], {"Killzone Momentum": 5}, tmp_path)
        live_engine = make_engine(["EURUSD"], {"Killzone Momentum": 5}, tmp_path)

        seed_specs = [
            (ts_of(13, 20), 1.0),
            (ts_of(13, 25), 1.01),
            (ts_of(13, 30), 1.02),
            (ts_of(13, 35), 1.03),
            (ts_of(13, 40), 1.04),
            (ts_of(13, 45), 1.05),
        ]
        db_path = write_store(
            tmp_path / "store.duckdb",
            [
                tf_store_row("EURUSD", "M5", t, o=o, h=o + 0.9, l=o - 0.7, c=o + 0.2, v=5.0 + i)
                for i, (t, o) in enumerate(seed_specs)
            ],
        )
        assert (
            warmup_seed.try_seed_engine(seeded_engine, now=NOW, env=ENV, db_path=db_path)
            is True
        )

        live_bars = [
            make_bar(
                datetime.fromtimestamp(t, tz=timezone.utc), o, o + 0.9, o - 0.7, o + 0.2, 5.0 + i
            )
            for i, (t, o) in enumerate(seed_specs)
        ]
        # Live continuation AFTER the seeded tail — the offline stand-in for
        # bars the live tick builder completes post-restart.
        continuation = [
            make_bar(datetime.fromtimestamp(t, tz=timezone.utc), o, o + 0.9, o - 0.7, o + 0.2, 9.0)
            for t, o in [(ts_of(13, 50), 1.06), (ts_of(13, 55), 1.07)]
        ]
        for b in live_bars:
            live_engine._store_bar(live_engine._bar_key("EURUSD", 5), b)
        for b in continuation:
            live_engine._store_bar(live_engine._bar_key("EURUSD", 5), b)
            seeded_engine._store_bar(seeded_engine._bar_key("EURUSD", 5), b)

        key = "EURUSD:5"
        assert len(seeded_engine._bars[key]) == len(live_engine._bars[key]) == len(live_bars) + len(continuation)
        assert seeded_engine._bars[key] == live_engine._bars[key]
