"""Card 7db19604 regression tests — import_ctrader_bars G3 backfill gate.

Default G3 semantics unchanged (staging earlier than existing => reject);
--allow-backfill admits an earlier staging slice ONLY when it is internally
contiguous (candle-aligned gaps, no duplicates) and joins the existing
series cleanly; gapped/duplicate slices still reject. --help must document
the flag. All tests are local (temp DuckDB files, no network, no
credentials).
"""

from __future__ import annotations

import datetime as _dt

import scripts.import_ctrader_bars as icb

SYMBOL = "EURUSD"
TF = "M15"
CANDLE = 900  # seconds

BASE = int(
    _dt.datetime(2026, 1, 10, tzinfo=_dt.timezone.utc).timestamp()
)


def _write_csv(path, ts_list, *, allow_ms: bool = False):
    import csv

    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["Date", "Open", "High", "Low", "Close", "Volume"])
        for i, ts in enumerate(ts_list):
            dt = _dt.datetime.fromtimestamp(ts, tz=_dt.timezone.utc)
            w.writerow([dt.strftime("%Y-%m-%d %H:%M"), 1.0, 1.1, 0.9, 1.05, 10 + i])


def _seed_existing(db_path, ts_list):
    con = icb.duckdb.connect(str(db_path))
    try:
        icb.ensure_schema(con)
        for ts in ts_list:
            con.execute(
                "INSERT INTO bars(timestamp_utc, symbol, timeframe, open, high, low, close, volume) "
                "VALUES (?, ?, ?, 1.0, 1.1, 0.9, 1.05, 5)",
                [ts, SYMBOL, TF],
            )
    finally:
        con.close()


def _run_import(csv_path, db_path, **kw):
    return icb.import_csv(
        csv_path=csv_path,
        db_path=db_path,
        symbol=SYMBOL,
        timeframe=TF,
        dry_run=True,
        **kw,
    )


class TestG3DefaultReject:
    def test_default_rejects_staging_earlier_than_existing(self, tmp_path):
        db = tmp_path / "m.duckdb"
        # Existing series starts at BASE (3 candles).
        _seed_existing(db, [BASE, BASE + CANDLE, BASE + 2 * CANDLE])
        # Staging slice starts 5 candles earlier.
        csv = tmp_path / "earlier.csv"
        _write_csv(csv, [BASE - 5 * CANDLE + i * CANDLE for i in range(3)])

        res = _run_import(csv, db)
        assert res["result"] == "error"
        assert "G3 pre-flight" in res["error"]
        assert "earlier" in res["error"]

    def test_default_reject_matches_existing_error_text(self, tmp_path):
        db = tmp_path / "m.duckdb"
        _seed_existing(db, [BASE])
        csv = tmp_path / "earlier.csv"
        _write_csv(csv, [BASE - 10 * CANDLE + i * CANDLE for i in range(3)])

        res = _run_import(csv, db)
        assert "Rejecting" in res["error"]
        assert "mislabelled" in res["error"]


class TestAllowBackfill:
    def test_backfill_accepts_contiguous_earlier_slice(self, tmp_path):
        db = tmp_path / "m.duckdb"
        _seed_existing(db, [BASE, BASE + CANDLE, BASE + 2 * CANDLE])
        # Contiguous earlier slice ending exactly one candle before BASE,
        # with a candle-aligned weekend-style gap inside the slice.
        ts = [BASE - 5 * CANDLE, BASE - 4 * CANDLE, BASE - 2 * CANDLE]  # aligned gap
        csv = tmp_path / "backfill.csv"
        _write_csv(csv, ts)

        res = _run_import(csv, db, allow_backfill=True)
        assert res["result"] == "ok", res
        assert res["preflight_ok"] is True

    def test_backfill_rejects_gapped_slice(self, tmp_path):
        db = tmp_path / "m.duckdb"
        _seed_existing(db, [BASE, BASE + CANDLE])
        # Partial-candle (non-aligned) gap inside the staging slice.
        ts = [BASE - 6 * CANDLE, BASE - 4 * CANDLE + 300, BASE - 2 * CANDLE]
        csv = tmp_path / "gapped.csv"
        _write_csv(csv, ts)

        res = _run_import(csv, db, allow_backfill=True)
        assert res["result"] == "error"
        assert "backfill gate" in res["error"]
        assert "gapped" in res["error"]

    def test_backfill_rejects_duplicate_timestamps(self, tmp_path):
        db = tmp_path / "m.duckdb"
        _seed_existing(db, [BASE])
        ts = [BASE - 3 * CANDLE, BASE - 3 * CANDLE, BASE - CANDLE]
        csv = tmp_path / "dup.csv"
        _write_csv(csv, ts)

        res = _run_import(csv, db, allow_backfill=True)
        assert res["result"] == "error"
        assert "duplicate" in res["error"]

    def test_backfill_rejects_slice_not_joining_existing(self, tmp_path):
        db = tmp_path / "m.duckdb"
        # Existing series offset 450s off the candle grid of the slice.
        _seed_existing(db, [BASE + 450, BASE + 450 + CANDLE])
        # Slice itself is contiguous but stops 1350s short of the existing
        # earliest — not a candle multiple => dirty join.
        ts = [BASE - 3 * CANDLE, BASE - 2 * CANDLE, BASE - CANDLE]
        csv = tmp_path / "dangling.csv"
        _write_csv(csv, ts)

        res = _run_import(csv, db, allow_backfill=True)
        assert res["result"] == "error"
        assert "join" in res["error"]


class TestHelpDocumentsFlag:
    def test_help_mentions_allow_backfill_and_contiguity(self):
        parser = icb.build_parser()
        help_text = parser.format_help()
        assert "--allow-backfill" in help_text
        assert "contiguity" in help_text.lower()

    def test_flag_defaults_off(self):
        args = icb.build_parser().parse_args(["--csv", "x.csv"])
        assert args.allow_backfill is False
        args = icb.build_parser().parse_args(["--csv", "x.csv", "--allow-backfill"])
        assert args.allow_backfill is True


class TestG3UnchangedOtherPaths:
    def test_fresh_symbol_still_accepted(self, tmp_path):
        db = tmp_path / "m.duckdb"
        csv = tmp_path / "fresh.csv"
        _write_csv(csv, [BASE + i * CANDLE for i in range(3)])

        res = _run_import(csv, db)
        assert res["result"] == "ok", res

    def test_staging_within_existing_range_still_accepted(self, tmp_path):
        db = tmp_path / "m.duckdb"
        _seed_existing(db, [BASE, BASE + CANDLE, BASE + 2 * CANDLE])
        csv = tmp_path / "overlap.csv"
        _write_csv(csv, [BASE, BASE + CANDLE])

        res = _run_import(csv, db)
        assert res["result"] == "ok", res
