"""Card 74760935 — tournament harness reader schema adapter (both variants).

The live data-engine DB carries the CURRENT writer bars schema
(``forex_bot.storage.market_duckdb_writer._BAR_DDL``, post 8254eefb),
which has NO ``spread_pips`` column.  The legacy pre-repair ``.bak``
artifact schema DOES.  ``tournament.harness.load_bars_for_window`` must
accept BOTH:

1. Legacy schema → per-bar ``spread_pips`` read from the column as-is
   (``df.attrs["spread_pips_source"] == "bars.spread_pips_column"``).
2. Current writer schema → ``spread_pips`` synthesized from the Liora
   venue spread table (``forex_bot.factory.spread_costs.default_spread_costs``;
   the same single source of truth the factory cost path uses), provenance
   recorded as ``df.attrs["spread_pips_source"] == "venue_spread_table"``.
   Unknown symbols fail LOUD — the harness never invents a spread value.

The negative control pins the ORIGINAL failure mode: the raw legacy-style
SELECT raises ``duckdb.BinderException`` on a current-schema DB (what
tsubaki hit during the e4e9ffb8 smoke executions).

Also pins the card 74760935 ``--smoke`` window re-baseline
(``_default_smoke_window()`` → 2026-09-01..2026-11-01, data-present in
the current writer-schema DB).

Targeted HR5 scope: run ONLY via ``scripts/run_test_scope.sh``
``tests/tournament/test_schema_adapter.py`` (optionally alongside the
other ``tests/tournament/*.py`` files the diff touches).
"""

from __future__ import annotations

import datetime as dt
import sys
from pathlib import Path

import duckdb
import pytest

# Tournament module imports — match the pre-existing
# tests/tournament/test_harness.py bootstrap (src + src/forex_bot on
# sys.path so ``tournament`` and ``forex_bot`` resolve).
_REPO = Path(__file__).resolve().parent.parent.parent
for _p in (str(_REPO / "src"), str(_REPO / "src" / "forex_bot")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from forex_bot.factory.spread_costs import default_spread_costs  # noqa: E402
from forex_bot.storage.market_duckdb_writer import _BAR_DDL  # noqa: E402
from tournament.harness import (  # noqa: E402
    TournamentHarness,
    TournamentEmptyWindow,
    _venue_spread_pips,
    load_bars_for_window,
)


ANCHOR = dt.datetime(2026, 9, 1, tzinfo=dt.timezone.utc)
"""Every fixture anchors here — inside the re-baselined --smoke window."""


# ── Schema fixtures ──────────────────────────────────────────────────────────


def _bar_rows(symbol: str, n: int, price_base: float = 2050.0):
    """Deterministic hourly bar tuples (epoch-second timestamps)."""
    base = int(ANCHOR.timestamp())
    rows = []
    price = price_base
    for i in range(n):
        wave = (i % 12) - 6
        price = price + wave * 0.05
        o = price
        c = price + wave * 0.02
        h = max(o, c) + 0.08
        low = min(o, c) - 0.08
        rows.append((base + i * 3600, o, h, low, c))
    return rows


def _write_legacy_bars(db_path: Path, symbol: str = "XAUUSD", n: int = 60) -> None:
    """LEGACY (pre-repair / .bak) bars schema — WITH ``spread_pips``."""
    con = duckdb.connect(str(db_path))
    try:
        con.execute(
            "CREATE TABLE bars ("
            "symbol VARCHAR, timeframe VARCHAR, timestamp_utc BIGINT, "
            "open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE, "
            "volume BIGINT, spread_pips DOUBLE)"
        )
        rows = [
            (symbol, "H1", ts, o, h, low, c, 1000, 1.2)
            for (ts, o, h, low, c) in _bar_rows(symbol, n)
        ]
        con.executemany("INSERT INTO bars VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
    finally:
        con.close()


def _write_current_bars(db_path: Path, symbol: str = "XAUUSD", n: int = 60) -> None:
    """CURRENT writer bars schema — EXACT ``market_duckdb_writer._BAR_DDL``.

    No ``spread_pips`` column; carries source / quality_flags / updated_at.
    Creating the table from the writer's own DDL constant means this test
    fails the moment the writer schema drifts, which is exactly the drift
    the adapter must track.
    """
    con = duckdb.connect(str(db_path))
    try:
        con.execute(_BAR_DDL)
        rows = [
            (symbol, "H1", ts, o, h, low, c, 1000.0, "live", None)
            for (ts, o, h, low, c) in _bar_rows(symbol, n)
        ]
        con.executemany(
            "INSERT INTO bars (symbol, timeframe, timestamp_utc, open, high, "
            "low, close, volume, source, quality_flags) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
    finally:
        con.close()


@pytest.fixture()
def legacy_duckdb(tmp_path: Path) -> Path:
    db = tmp_path / "legacy.duckdb"
    _write_legacy_bars(db)
    return db


@pytest.fixture()
def current_duckdb(tmp_path: Path) -> Path:
    db = tmp_path / "current.duckdb"
    _write_current_bars(db)
    return db


# ── Negative control: the original failure mode ──────────────────────────────


def test_raw_legacy_query_binder_fails_on_current_schema(tmp_path: Path) -> None:
    """The pre-adapter SELECT (spread_pips unconditionally) MUST crash on
    the current writer schema — this is the card 74760935 failure mode
    from tsubaki's e4e9ffb8 smoke evidence, pinned so the adapter's
    reason for existence stays provable."""
    db = tmp_path / "negative-control.duckdb"
    _write_current_bars(db)
    con = duckdb.connect(str(db), read_only=True)
    try:
        with pytest.raises(duckdb.BinderException):
            con.execute(
                "SELECT timestamp_utc, open, high, low, close, volume, spread_pips "
                "FROM bars WHERE symbol = 'XAUUSD' AND timeframe = 'H1'"
            )
    finally:
        con.close()
        db.unlink(missing_ok=True)


def test_current_fixture_matches_writer_ddl(tmp_path: Path) -> None:
    """The current-schema fixture's column set equals the writer DDL's —
    schema drift in either direction fails this test."""
    ddl_path = tmp_path / "ddl.duckdb"
    con = duckdb.connect(str(ddl_path))
    try:
        con.execute(_BAR_DDL)
        ddl_cols = {
            r[0].lower()
            for r in con.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'bars'"
            ).fetchall()
        }
    finally:
        con.close()

    fx_path = tmp_path / "fixture.duckdb"
    _write_current_bars(fx_path)
    con = duckdb.connect(str(fx_path))
    try:
        fx_cols = {
            r[0].lower()
            for r in con.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'bars'"
            ).fetchall()
        }
    finally:
        con.close()

    assert "spread_pips" not in fx_cols, (
        "current writer schema unexpectedly grew a spread_pips column — "
        "the adapter's venue-table fallback needs re-review"
    )
    assert fx_cols == ddl_cols


# ── Variant 1: legacy schema (spread_pips column present) ────────────────────


def test_legacy_schema_reads_spread_column(legacy_duckdb: Path) -> None:
    df, raw = load_bars_for_window(legacy_duckdb, symbol="XAUUSD", timeframe="H1")
    assert raw == 60
    assert "spread_pips" in df.columns
    # Per-bar values come from the COLUMN, not the venue table.
    assert (df["spread_pips"] == 1.2).all()
    assert df.attrs["spread_pips_source"] == "bars.spread_pips_column"


# ── Variant 2: current writer schema (venue-table fallback) ─────────────────


def test_current_schema_xauusd_spread_from_venue_table(current_duckdb: Path) -> None:
    df, raw = load_bars_for_window(current_duckdb, symbol="XAUUSD", timeframe="H1")
    assert raw == 60
    assert "spread_pips" in df.columns
    liora = default_spread_costs().get("XAUUSD").spread_pips
    assert liora == 3.0  # Liora ground rule, not a local literal
    assert (df["spread_pips"] == liora).all()
    assert df.attrs["spread_pips_source"] == "venue_spread_table"


def test_current_schema_eurusd_and_usdjpy_fallbacks(tmp_path: Path) -> None:
    """Every Liora-registered symbol resolves its OWN ground-rule spread."""
    for symbol, expected in (("EURUSD", 1.5), ("USDJPY", 1.2)):
        db = tmp_path / f"{symbol.lower()}.duckdb"
        _write_current_bars(db, symbol=symbol, n=10)
        df, _ = load_bars_for_window(db, symbol=symbol, timeframe="H1")
        assert (df["spread_pips"] == expected).all(), symbol
        assert df.attrs["spread_pips_source"] == "venue_spread_table"


def test_current_schema_unknown_symbol_fails_loud(tmp_path: Path) -> None:
    """A symbol outside the Liora table must NOT get an invented spread."""
    db = tmp_path / "btc.duckdb"
    _write_current_bars(db, symbol="BTCUSD", n=10)
    with pytest.raises(KeyError) as excinfo:
        load_bars_for_window(db, symbol="BTCUSD", timeframe="H1")
    msg = str(excinfo.value)
    assert "BTCUSD" in msg
    assert "venue spread-table" in msg


def test_current_schema_empty_window_reports_window_not_symbol(tmp_path: Path) -> None:
    """Empty window wins over symbol coverage: TournamentEmptyWindow, not
    the venue-table KeyError (window diagnostics are what an operator needs)."""
    db = tmp_path / "empty-window.duckdb"
    _write_current_bars(db, symbol="XAUUSD", n=10)
    with pytest.raises(TournamentEmptyWindow):
        load_bars_for_window(
            db, symbol="XAUUSD", timeframe="H1", start_date="2024-01-01",
            end_date="2024-03-01",
        )


def test_venue_spread_pips_helper_matches_liora_table() -> None:
    table = default_spread_costs()
    for symbol in table.symbols:
        assert _venue_spread_pips(symbol) == table.get(symbol).spread_pips
    with pytest.raises(KeyError):
        _venue_spread_pips("BTCUSD")


# ── Harness provenance + CLI window re-baseline pins ─────────────────────────


def test_harness_meta_records_spread_pips_source(current_duckdb: Path) -> None:
    """TournamentHarness.run() surfaces the adapter's provenance in
    bar_window_meta so a scorecard consumer can tell which spread path fed
    the run (venue fallback vs legacy column)."""
    harness = TournamentHarness(
        strategy_ids=["srmr_plus", "bb_rsi_reversion"],
        db_path=current_duckdb,
        symbol="XAUUSD",
        timeframe="H1",
        start_date="2026-09-01",
        end_date="2026-11-01",
    )
    harness.run()  # rows may be empty on the synthetic walk — provenance is set before the strategy loop
    assert harness.bar_window_meta["spread_pips_source"] == "venue_spread_table"
    assert harness.bar_window_meta["bars_loaded"] == 60


def test_smoke_window_rebaselined_to_data_present_slice() -> None:
    """Card 74760935 AC2: the --smoke default window is pinned to the
    data-present 2026-09-01..2026-11-01 slice (1009 XAUUSD H1 bars in the
    hash-pinned current-schema snapshot); the 2024 pin had 0 bars."""
    scripts_dir = str(_REPO / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    from scripts.run_tournament import _default_smoke_window  # type: ignore[import-not-found]

    assert _default_smoke_window() == ("2026-09-01", "2026-11-01")
