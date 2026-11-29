"""Card 6050b7f4 — tournament candidate param-injection adapter.

m1 — holdout-exclusion assert in the bar loader (governance: burnt OOS
     never re-evaluated; first-fire finding 2026-11-17).  ``bars_legacy_v1``
     (and any ``bars`` variant carrying the column) flags withheld
     out-of-sample bars via ``is_holdout``; a window overlapping a flagged
     bar must LOUDLY REFUSE to load, and the enforcement outcome must
     travel into the scorecard meta.
m2 — candidate param injection (``--candidates`` → per-candidate strategy
     params; candidate_id provenance; params-verifiably-applied).
m3 — 43/43 consolidated-retally load dry-run + backward-compat parity.

Run via::

    bash scripts/run_test_scope.sh tests/test_tournament_candidates.py

NO full suite (HR5).
"""

from __future__ import annotations

import datetime as dt
import json
import sys
from pathlib import Path

import duckdb
import pytest

# Tournament module imports — match the pre-existing
# tests/tournament/test_harness.py bootstrap (src + src/forex_bot on
# sys.path so ``tournament`` and ``forex_bot`` resolve).
_REPO = Path(__file__).resolve().parent.parent
for _p in (str(_REPO / "src"), str(_REPO / "src" / "forex_bot")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tournament.candidates import (  # noqa: E402
    FAMILY_TO_STRATEGY_CLASS,
    CandidateSpec,
    load_candidates_file,
)
from tournament.harness import (  # noqa: E402
    HoldoutScanResult,
    TournamentEmptyWindow,
    TournamentHarness,
    TournamentHoldoutViolation,
    _build_strategy_instance,
    load_bars_for_window,
)

ANCHOR = dt.datetime(2026, 9, 1, tzinfo=dt.timezone.utc)
"""Bars fixture anchor — inside the re-baselined --smoke window (74760935)."""

WINDOW = ("2026-09-01", "2026-09-03")
"""Loader window for the 60-bar fixtures (ANCHOR .. ANCHOR+60h)."""


# ── Fixtures ─────────────────────────────────────────────────────────────────


def _bar_rows(n: int, anchor: dt.datetime = ANCHOR):
    """Deterministic hourly bar tuples (epoch-second timestamps)."""
    base = int(anchor.timestamp())
    rows = []
    price = 2050.0
    for i in range(n):
        wave = (i % 12) - 6
        price = price + wave * 0.05
        o = price
        c = price + wave * 0.02
        h = max(o, c) + 0.08
        low = min(o, c) - 0.08
        rows.append((base + i * 3600, o, h, low, c))
    return rows


def _write_current_bars(db_path: Path, symbol: str = "XAUUSD", n: int = 60,
                        extra_holdout_col: bool = False) -> None:
    """CURRENT writer bars schema (no spread_pips) + optional is_holdout col."""
    con = duckdb.connect(str(db_path))
    try:
        holdout_col = ", is_holdout BOOLEAN" if extra_holdout_col else ""
        con.execute(
            "CREATE TABLE bars ("
            "symbol VARCHAR, timeframe VARCHAR, timestamp_utc BIGINT, "
            "open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE, "
            "volume DOUBLE, source VARCHAR, quality_flags VARCHAR,"
            "updated_at TIMESTAMP WITH TIME ZONE" + holdout_col + ")"
        )
        rows = [
            (symbol, "H1", ts, o, h, low, c, 1000.0, "live", None)
            + ((False,) if extra_holdout_col else ())
            for (ts, o, h, low, c) in _bar_rows(n)
        ]
        if extra_holdout_col:
            con.executemany(
                "INSERT INTO bars (symbol, timeframe, timestamp_utc, open, "
                "high, low, close, volume, source, quality_flags, is_holdout) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
        else:
            con.executemany(
                "INSERT INTO bars (symbol, timeframe, timestamp_utc, open, "
                "high, low, close, volume, source, quality_flags) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
    finally:
        con.close()


def _write_legacy_holdout(db_path: Path, flagged_ts: list[int],
                          symbol: str = "XAUUSD") -> None:
    """bars_legacy_v1 with the REAL snap schema incl. ``is_holdout``."""
    con = duckdb.connect(str(db_path))
    try:
        con.execute(
            "CREATE TABLE bars_legacy_v1 ("
            "timestamp_utc BIGINT, symbol VARCHAR, timeframe VARCHAR, "
            "open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE, "
            "volume BIGINT, spread_pips DOUBLE, is_holdout BOOLEAN)"
        )
        flagged = set(flagged_ts)
        rows = [
            (ts, symbol, "H1", 2050.0, 2051.0, 2049.0, 2050.5, 1000, 1.2,
             ts in flagged)
            for (ts, _o, _h, _l, _c) in _bar_rows(60)
        ]
        con.executemany(
            "INSERT INTO bars_legacy_v1 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
    finally:
        con.close()


# ── m1: holdout-exclusion assert ─────────────────────────────────────────────


class TestHoldoutExclusion:
    """Burnt OOS must never be re-evaluated (first-fire governance)."""

    def test_holdout_flag_in_window_raises(self, tmp_path: Path) -> None:
        """A window overlapping an is_holdout bar must LOUDLY refuse."""
        db = tmp_path / "holdout-in.duckdb"
        _write_current_bars(db)
        flagged_ts = int(ANCHOR.timestamp()) + 24 * 3600  # inside the window
        _write_legacy_holdout(db, [flagged_ts])

        with pytest.raises(TournamentHoldoutViolation) as excinfo:
            load_bars_for_window(db, symbol="XAUUSD", timeframe="H1",
                                 start_date=WINDOW[0], end_date=WINDOW[1])
        assert "bars_legacy_v1=1" in str(excinfo.value.detail)
        # Subclass contract: existing except TournamentEmptyWindow handlers
        # (CLI exit-1 path) must catch it unchanged.
        assert isinstance(excinfo.value, TournamentEmptyWindow)

    def test_holdout_flag_outside_window_loads(self, tmp_path: Path) -> None:
        """A flagged bar OUTSIDE the window must not block the load."""
        db = tmp_path / "holdout-out.duckdb"
        _write_current_bars(db)
        outside_ts = int(ANCHOR.timestamp()) - 30 * 86400
        _write_legacy_holdout(db, [outside_ts])

        df, raw = load_bars_for_window(db, symbol="XAUUSD", timeframe="H1",
                                       start_date=WINDOW[0], end_date=WINDOW[1])
        assert raw == 60
        assert df.attrs["holdout_exclusion"] == "enforced"
        assert df.attrs["holdout_registry"] == "bars_legacy_v1"

    def test_no_holdout_registry_records_none(self, tmp_path: Path) -> None:
        """A DB with no holdout registry records ``none`` — never invents."""
        db = tmp_path / "no-registry.duckdb"
        _write_current_bars(db)

        df, raw = load_bars_for_window(db, symbol="XAUUSD", timeframe="H1",
                                       start_date=WINDOW[0], end_date=WINDOW[1])
        assert raw == 60
        assert df.attrs["holdout_registry"] == "none"
        assert df.attrs["holdout_exclusion"] == "enforced"

    def test_bars_table_holdout_flag_checked(self, tmp_path: Path) -> None:
        """A live ``bars`` table carrying is_holdout is scanned too."""
        db = tmp_path / "bars-flagged.duckdb"
        _write_current_bars(db, extra_holdout_col=True)
        flagged_ts = int(ANCHOR.timestamp()) + 12 * 3600
        con = duckdb.connect(str(db))
        try:
            con.execute("UPDATE bars SET is_holdout = TRUE WHERE timestamp_utc = ?",
                        [flagged_ts])
        finally:
            con.close()

        with pytest.raises(TournamentHoldoutViolation) as excinfo:
            load_bars_for_window(db, symbol="XAUUSD", timeframe="H1",
                                 start_date=WINDOW[0], end_date=WINDOW[1])
        assert "bars=1" in str(excinfo.value.detail)

    def test_harness_meta_records_enforcement(self, tmp_path: Path) -> None:
        """run() states the holdout outcome in bar_window_meta."""
        db = tmp_path / "meta.duckdb"
        _write_current_bars(db, n=80)
        _write_legacy_holdout(db, [])  # registry present, zero flags

        harness = TournamentHarness(
            strategy_ids=["bb_rsi_reversion"],
            db_path=db,
            symbol="XAUUSD",
            timeframe="H1",
            start_date=WINDOW[0],
            end_date=WINDOW[1],
        )
        scorecard = harness.run()
        harness_meta = scorecard.meta["harness_meta"]
        assert harness_meta["holdout_exclusion"] == "enforced"
        assert harness_meta["holdout_registry"] == "bars_legacy_v1"


class TestHoldoutScanResult:
    """Unit contract for the scan-result carrier."""

    def test_empty_registry_description(self) -> None:
        res = HoldoutScanResult(counts={})
        assert res.total == 0
        assert res.registry_description == "none"

    def test_counts_aggregate_and_sort(self) -> None:
        res = HoldoutScanResult(counts={"bars_legacy_v1": 2, "bars": 1})
        assert res.total == 3
        assert res.registry_description == "bars+bars_legacy_v1"


# ── m2: candidate param injection ────────────────────────────────────────────


class TestParamInjection:
    """_build_strategy_instance injects per-candidate params, fail-loud."""

    def test_v2_override_applied(self) -> None:
        inst = _build_strategy_instance(
            "kz-adx-v5", symbol="EURUSD", param_overrides={"adx_threshold": 18.9}
        )
        assert inst.adx_threshold == pytest.approx(18.9)
        assert inst.config.symbol == "EURUSD"

    def test_v2_default_path_unchanged(self) -> None:
        """No overrides → family default (byte-identical legacy behavior)."""
        inst = _build_strategy_instance("kz-adx-v5", symbol="EURUSD")
        assert inst.adx_threshold == pytest.approx(22.0)

    def test_dc_rsi_donchian_override(self) -> None:
        inst = _build_strategy_instance(
            "dc-rsi-v5", symbol="USDJPY", param_overrides={"donchian_period": 31}
        )
        assert inst.donchian_period == 31

    def test_unknown_param_key_raises(self) -> None:
        with pytest.raises(ValueError, match="bogus_key"):
            _build_strategy_instance(
                "kz-adx-v5", symbol="EURUSD", param_overrides={"bogus_key": 1}
            )

    def test_unknown_strategy_class_raises(self) -> None:
        with pytest.raises(KeyError):
            _build_strategy_instance("no-such-class")


class TestCandidatesLoading:
    """Ingestion: card format inline + retally format via wave-file resolver."""

    @staticmethod
    def _write_wave_candidate(
        root: Path, stem: str, params: dict, *, family: str = "killzone_adx_grid_v5"
    ) -> Path:
        d = root / "data" / "bqes2" / "some-wave" / "candidates"
        d.mkdir(parents=True, exist_ok=True)
        p = d / f"{stem}.json"
        p.write_text(
            json.dumps(
                {
                    "schema": "fanout_candidate_v1",
                    "candidate_id": stem,
                    "family": family,
                    "params": params,
                }
            )
        )
        return p

    def test_card_format_inline_params(self, tmp_path: Path) -> None:
        f = tmp_path / "cands.json"
        f.write_text(
            json.dumps(
                [
                    {
                        "candidate_id": "c-1",
                        "strategy_class": "kz-adx-v5",
                        "params": {"adx_threshold": 19.5},
                        "symbol": "eurusd",
                        "timeframe": "M5",
                    }
                ]
            )
        )
        specs = load_candidates_file(f, wave_roots=[tmp_path / "unused"])
        assert len(specs) == 1
        s = specs[0]
        assert isinstance(s, CandidateSpec)
        assert s.strategy_class == "kz-adx-v5"
        assert s.params == {"adx_threshold": 19.5}
        assert s.symbol == "EURUSD"
        assert s.timeframe == "M5"
        assert s.params_source == "inline"

    def test_unknown_strategy_class_fails_loud(self, tmp_path: Path) -> None:
        f = tmp_path / "cands.json"
        f.write_text(
            json.dumps(
                [
                    {
                        "candidate_id": "c-1",
                        "strategy_class": "no-such-class",
                        "params": {"adx_threshold": 19.5},
                        "symbol": "EURUSD",
                        "timeframe": "M5",
                    }
                ]
            )
        )
        with pytest.raises(KeyError, match="no-such-class"):
            load_candidates_file(f, wave_roots=[tmp_path])

    def test_unknown_family_fails_loud(self, tmp_path: Path) -> None:
        f = tmp_path / "retally.json"
        f.write_text(
            json.dumps(
                {
                    "combined_qualifiers_sorted_by_mean_pf_desc": [
                        {
                            "candidate_id": "x-m5-eurusd-1",
                            "family": "mystery_grid_v9",
                            "symbol": "EURUSD",
                            "tf": "M5",
                        }
                    ]
                }
            )
        )
        with pytest.raises(ValueError, match="mystery_grid_v9"):
            load_candidates_file(f, wave_roots=[tmp_path])

    def test_retally_resolves_params_from_wave_file(self, tmp_path: Path) -> None:
        wave_root = tmp_path / "wt-a"
        self._write_wave_candidate(
            wave_root,
            "kz-adx-m5-usdjpy-rnd20261107-47",
            {"adx_threshold": 21.5},
        )
        f = tmp_path / "retally.json"
        f.write_text(
            json.dumps(
                {
                    "combined_qualifiers_sorted_by_mean_pf_desc": [
                        {
                            "candidate_id": "kz-adx-m5-usdjpy-rnd20261107-47",
                            "family": "killzone_adx_grid_v5",
                            "symbol": "USDJPY",
                            "tf": "M5",
                            "mean_pf": 1.05,
                            "wave": "wave2",
                        }
                    ]
                }
            )
        )
        specs = load_candidates_file(f, wave_roots=[wave_root / "data" / "bqes2"])
        assert len(specs) == 1
        s = specs[0]
        assert s.params == {"adx_threshold": 21.5}
        assert s.strategy_class == "kz-adx-v5"
        assert s.params_source.endswith("kz-adx-m5-usdjpy-rnd20261107-47.json")
        assert s.extra["wave"] == "wave2"

    def test_grid_id_fallback_resolves_symbol_free_file(self, tmp_path: Path) -> None:
        """Shared grid manifests use the symbol-free id — must still resolve."""
        wave_root = tmp_path / "wt-a"
        self._write_wave_candidate(
            wave_root,
            "dc-rsi-m5-rnd20261107-15",
            {"donchian_period": 18},
            family="donchian_rsi_grid_v5",
        )
        f = tmp_path / "retally.json"
        f.write_text(
            json.dumps(
                {
                    "combined_qualifiers_sorted_by_mean_pf_desc": [
                        {
                            "candidate_id": "dc-rsi-m5-gbpusd-rnd20261107-15",
                            "family": "donchian_rsi_grid_v5",
                            "symbol": "GBPUSD",
                            "tf": "M5",
                        }
                    ]
                }
            )
        )
        specs = load_candidates_file(f, wave_roots=[wave_root / "data" / "bqes2"])
        assert specs[0].params == {"donchian_period": 18}
        assert specs[0].strategy_class == "dc-rsi-v5"

    def test_unresolvable_candidate_fails_loud(self, tmp_path: Path) -> None:
        f = tmp_path / "retally.json"
        f.write_text(
            json.dumps(
                {
                    "combined_qualifiers_sorted_by_mean_pf_desc": [
                        {
                            "candidate_id": "kz-adx-m5-usdjpy-rnd99999999-99",
                            "family": "killzone_adx_grid_v5",
                            "symbol": "USDJPY",
                            "tf": "M5",
                        }
                    ]
                }
            )
        )
        with pytest.raises(ValueError, match="rnd99999999-99"):
            load_candidates_file(f, wave_roots=[tmp_path / "empty-root"])

    def test_family_map_is_closed_and_correct(self) -> None:
        """Both paper-gate families map to REGISTERED v5 strategy ids."""
        assert set(FAMILY_TO_STRATEGY_CLASS) == {
            "killzone_adx_grid_v5",
            "donchian_rsi_grid_v5",
        }
        for sc in FAMILY_TO_STRATEGY_CLASS.values():
            assert sc in __import__(
                "tournament.harness", fromlist=["STRATEGY_CLASS_MAP"]
            ).STRATEGY_CLASS_MAP


# ── m2/m3: end-to-end + CLI ───────────────────────────────────────────────


def _trend_bar_rows(n: int = 90, anchor: dt.datetime = ANCHOR):
    """EUR-scale TRENDING bars (40 up, 50 down) so Donchian breakouts fire."""
    base = int(anchor.timestamp())
    rows = []
    price = 1.0800
    for i in range(n):
        step = 0.00008 if i < 40 else -0.00012
        o = price
        c = price + step
        price = c
        h = max(o, c) + 0.00004
        low = min(o, c) - 0.00004
        rows.append((base + i * 3600, o, h, low, c))
    return rows


def _write_eurusd_trend_bars(db_path: Path, n: int = 90) -> None:
    """Current-writer-schema EURUSD bars with a real trend shape."""
    con = duckdb.connect(str(db_path))
    try:
        con.execute(
            "CREATE TABLE bars ("
            "symbol VARCHAR, timeframe VARCHAR, timestamp_utc BIGINT, "
            "open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE, "
            "volume DOUBLE, source VARCHAR, quality_flags VARCHAR, "
            "updated_at TIMESTAMP WITH TIME ZONE)"
        )
        rows = [
            ("EURUSD", "H1", ts, o, h, low, c, 1000.0, "live", None)
            for (ts, o, h, low, c) in _trend_bar_rows(n)
        ]
        con.executemany(
            "INSERT INTO bars (symbol, timeframe, timestamp_utc, open, high, "
            "low, close, volume, source, quality_flags) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
    finally:
        con.close()


class TestParamsVerifiablyApplied:
    """AC2: same-family candidates with differing params → differing rows."""

    def test_harness_rows_differ_by_params(self, tmp_path: Path) -> None:
        db = tmp_path / "eurusd.duckdb"
        _write_eurusd_trend_bars(db)
        common = dict(
            db_path=db,
            symbol="EURUSD",
            timeframe="H1",
            start_date=WINDOW[0],
            end_date=WINDOW[1],
        )
        fast = TournamentHarness(
            strategy_ids=["dc-rsi-v5"],
            param_overrides_by_strategy={"dc-rsi-v5": {"donchian_period": 5}},
            **common,
        ).run()
        slow = TournamentHarness(
            strategy_ids=["dc-rsi-v5"],
            param_overrides_by_strategy={"dc-rsi-v5": {"donchian_period": 40}},
            **common,
        ).run()
        assert len(fast.rows) == 1 and len(slow.rows) == 1
        f_row, s_row = fast.rows[0], slow.rows[0]
        # The params must VERIFIABLY reach the simulator: differing grid
        # points → differing result rows (not two copies of the default).
        assert (f_row.trade_count, f_row.return_pct) != (
            s_row.trade_count,
            s_row.return_pct,
        )
        assert f_row.trade_count > 0 or s_row.trade_count > 0


class TestCandidatesCli:
    """CLI surface: --dry-run + --candidates full run (subprocess, real CLI)."""

    @staticmethod
    def _run_cli(*args: str) -> "object":
        import os
        import subprocess

        return subprocess.run(  # noqa: S603 — fixed argv built by the test
            [
                sys.executable,
                str(_REPO / "scripts" / "run_tournament.py"),
                *args,
            ],
            capture_output=True,
            text=True,
            timeout=120,
            env={**os.environ, "AYUMI_DISABLE_DB_PERSIST": "1"},
        )

    @staticmethod
    def _card_file(tmp_path: Path, entries: list[dict]) -> Path:
        f = tmp_path / "cands.json"
        f.write_text(json.dumps(entries))
        return f

    def test_dry_run_ok_and_manifest(self, tmp_path: Path) -> None:
        f = self._card_file(
            tmp_path,
            [
                {
                    "candidate_id": "c-1",
                    "strategy_class": "kz-adx-v5",
                    "params": {"adx_threshold": 18.9},
                    "symbol": "EURUSD",
                    "timeframe": "M5",
                }
            ],
        )
        out = tmp_path / "manifest.json"
        proc = self._run_cli(
            "--candidates", str(f), "--dry-run", "--output", str(out)
        )
        assert proc.returncode == 0, proc.stderr
        assert "CANDIDATES_DRY_RUN_OK" in proc.stdout
        manifest = json.loads(out.read_text())
        assert manifest["ingested"] == 1
        assert manifest["candidates"][0]["params_applied"] == {"adx_threshold": 18.9}

    def test_dry_run_unresolvable_param_fails_loud(self, tmp_path: Path) -> None:
        f = self._card_file(
            tmp_path,
            [
                {
                    "candidate_id": "c-bad",
                    "strategy_class": "kz-adx-v5",
                    "params": {"not_a_real_param": 1},
                    "symbol": "EURUSD",
                    "timeframe": "M5",
                }
            ],
        )
        proc = self._run_cli("--candidates", str(f), "--dry-run")
        assert proc.returncode == 1
        assert "CANDIDATES_DRY_RUN_FAIL" in proc.stderr

    def test_smoke_and_candidates_are_mutually_exclusive(self, tmp_path: Path) -> None:
        f = self._card_file(tmp_path, [])
        proc = self._run_cli("--candidates", str(f), "--smoke")
        assert proc.returncode != 0
        assert "mutually exclusive" in proc.stderr

    def test_full_run_two_candidates_provenance(self, tmp_path: Path) -> None:
        """AC1+AC2 at CLI level: 2 candidates in → 2 rows, owner-mapped."""
        db = tmp_path / "eurusd.duckdb"
        _write_eurusd_trend_bars(db)
        f = self._card_file(
            tmp_path,
            [
                {
                    "candidate_id": "dc-p5",
                    "strategy_class": "dc-rsi-v5",
                    "params": {"donchian_period": 5},
                    "symbol": "EURUSD",
                    "timeframe": "H1",
                },
                {
                    "candidate_id": "dc-p40",
                    "strategy_class": "dc-rsi-v5",
                    "params": {"donchian_period": 40},
                    "symbol": "EURUSD",
                    "timeframe": "H1",
                },
            ],
        )
        out = tmp_path / "scorecard.json"
        proc = self._run_cli(
            "--candidates", str(f),
            "--window", "2026-09-01:2026-09-03",
            "--db-path", str(db),
            "--output", str(out),
        )
        assert "TOURNAMENT_OK" in proc.stdout, (
            f"rc={proc.returncode} stderr={proc.stderr[-800:]}"
        )
        payload = json.loads(out.read_text())
        assert len(payload["rows"]) == 2
        meta = payload["meta"]
        owner = meta["row_owner"]
        assert owner == ["dc-p5", "dc-p40"]
        cands = meta["candidates"]
        assert cands[0]["params_applied"] == {"donchian_period": 5}
        assert cands[1]["params_applied"] == {"donchian_period": 40}
        r0, r1 = payload["rows"][0], payload["rows"][1]
        assert (r0["trade_count"], r0["return_pct"]) != (
            r1["trade_count"],
            r1["return_pct"],
        )

    def test_missing_candidates_file_fails_loud(self, tmp_path: Path) -> None:
        proc = self._run_cli(
            "--candidates", str(tmp_path / "nope.json"), "--dry-run"
        )
        assert proc.returncode == 1
        assert "not found" in proc.stderr
