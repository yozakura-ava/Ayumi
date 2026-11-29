"""Targeted tests for the tournament smoke fail-loud guard (card e4e9ffb8).

Pins the partial-skip false-green scenario: a tournament CLI run where
>=1 strategy produced scorecard rows but other requested strategies were
skipped by the harness's skip-and-continue (82d33f73) used to exit 0
with ``TOURNAMENT_OK`` — a silent green despite documented casualties.

Post-guard (card e4e9ffb8) the CLI must:

- zero-candidates (rows=0) -> exit 1 + one SKIP-REASON line per
  requested strategy (82d33f73 guard extended with per-item reasons),
- partial-inputs (rows>=1 AND skipped) -> exit 1 + SKIP-REASON lines +
  ``TOURNAMENT_PARTIAL_FAIL`` summary (the false-green pin),
- missing-artifacts (output JSON absent/invalid after write) -> exit 1,
- green path (all requested strategies produce rows) -> exit 0 with
  ``TOURNAMENT_OK`` and NO SKIP-REASON lines.

Run via::

    bash scripts/run_test_scope.sh tests/tournament/test_smoke_fail_loud_guard.py

NO full suite (HR5).

Test seams
----------
- Real-harness tests use synthetic DuckDB fixtures (same shape as
  ``tests/test_tournament_smoke_parity.py``).  The deterministic partial
  scenario pins the signal SOURCE: ``_extract_signals_from_strategy`` is
  monkeypatched to force one producer (srmr_plus emits one valid signal
  tuple) and one casualty (bb_rsi_reversion raises) — the real harness
  run(), trade simulation, scorecard build and CLI guards all execute.
- CLI-seam tests monkeypatch ``scripts.run_tournament.TournamentHarness``
  with a fabricated Scorecard to pin guard decisions (unknown-id line,
  artifact guard, green exit code) without DB dependence.

All CLI runs set ``AYUMI_DISABLE_DB_PERSIST=1`` so tests never touch the
production scorecard DB (stats_persistence explicit opt-out).
"""

from __future__ import annotations

import datetime as dt
import sys
from pathlib import Path

import duckdb
import pytest

# Ensure harness + scripts imports resolve (mirrors pytest.ini pythonpath).
_REPO = Path(__file__).resolve().parents[2]
for _p in (
    str(_REPO / "src"),
    str(_REPO / "src" / "forex_bot"),
    str(_REPO / "scripts"),
):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tournament import TournamentHarness  # noqa: E402
from tournament.scorecard import Scorecard, ScorecardRow  # noqa: E402

import tournament.harness as harness_mod  # noqa: E402


# ── Synthetic DuckDB fixtures (60/120 H1 bars XAUUSD) ────────────────────


def _make_synthetic_duckdb(db_path: Path, *, n_bars: int) -> None:
    con = duckdb.connect(str(db_path))
    try:
        con.execute(
            "CREATE TABLE bars ("
            "symbol VARCHAR, timeframe VARCHAR, timestamp_utc BIGINT, "
            "open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE, "
            "volume BIGINT, spread_pips DOUBLE)"
        )
        base = int(
            dt.datetime(2024, 1, 1, tzinfo=dt.timezone.utc).timestamp()
        )
        rows = []
        for i in range(n_bars):
            wave = ((i * 7) % 23) - 11
            price = 2050.0 + wave * 0.8
            o = price
            c = price + wave * 0.3
            rows.append(
                (
                    "XAUUSD", "H1", base + i * 3600, o,
                    max(o, c) + 0.6, min(o, c) - 0.6, c, 1000, 1.2,
                )
            )
        con.executemany(
            "INSERT INTO bars VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", rows
        )
    finally:
        con.close()


@pytest.fixture()
def no_signal_db(tmp_path: Path) -> Path:
    """60 H1 bars — both default strategies skip (parity-fixture shape)."""
    db = tmp_path / "no_signal_60.duckdb"
    _make_synthetic_duckdb(db, n_bars=60)
    return db


@pytest.fixture()
def any_db(tmp_path: Path) -> Path:
    """120 H1 bars — data source for the forced partial scenario."""
    db = tmp_path / "bars_120.duckdb"
    _make_synthetic_duckdb(db, n_bars=120)
    return db


@pytest.fixture(autouse=True)
def _no_db_persist(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never touch the production scorecard DB from tests."""
    monkeypatch.setenv("AYUMI_DISABLE_DB_PERSIST", "1")


def _run_cli(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> int:
    from scripts import run_tournament as cli  # type: ignore[import-not-found]

    monkeypatch.setattr(
        sys, "argv", ["run_tournament", *argv]
    )
    code = cli.main(argv)
    captured = capsys.readouterr()
    combined = captured.out + "\n" + captured.err
    # Expose captured output on the assertion helper surface.
    _run_cli.last_output = combined  # type: ignore[attr-defined]
    return code


# ── THE pin: partial-skip false-green -> exit 1 with reason lines ────────


class TestPartialSkipFailLoud:
    """rows >= 1 with skipped strategies must NOT exit 0 (card e4e9ffb8)."""

    def test_real_harness_partial_skip_exits_nonzero(
        self,
        any_db: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Real harness end-to-end: srmr_plus forced to produce one valid
        signal (real trade sim, real scorecard row); bb_rsi_reversion
        forced to raise during extraction (harness marks it skipped,
        reason=signal_extraction_error).  Pre-guard this run exited 0
        with TOURNAMENT_OK; post-guard it must exit 1 with a SKIP-REASON
        line naming bb_rsi_reversion and a TOURNAMENT_PARTIAL_FAIL
        summary."""
        original = harness_mod._extract_signals_from_strategy

        # harness calls _extract_signals_from_strategy with param_overrides=
        # since e4848968 (card 6050b7f4 m2 candidate param-injection adapter).
        def forced_partial(strategy_id: str, df, *, symbol=None, param_overrides=None):
            if strategy_id == "bb_rsi_reversion":
                raise RuntimeError("forced extraction failure (test)")
            assert strategy_id == "srmr_plus"
            # 4-tuple: (bar_idx, sl, tp, dir) — SL 2040 sits inside the
            # synthetic price range, so the trade closes and yields a row.
            return [(10, 2040.0, 2060.0, 1)]

        monkeypatch.setattr(
            harness_mod,
            "_extract_signals_from_strategy",
            forced_partial,
        )
        out = tmp_path / "partial.json"
        code = _run_cli(
            monkeypatch,
            capsys,
            [
                "--strategies", "srmr_plus", "bb_rsi_reversion",
                "--symbol", "XAUUSD",
                "--timeframe", "H1",
                "--window", "2024-01-01:2024-01-05",
                "--db-path", str(any_db),
                "--output", str(out),
            ],
        )
        output = _run_cli.last_output  # type: ignore[attr-defined]
        assert code == 1, (
            f"PARTIAL-SKIP FALSE-GREEN REGRESSION: CLI exited {code} on a "
            f"run with skipped strategies; must exit non-zero (card "
            f"e4e9ffb8). Output was:\n{output}"
        )
        assert "SKIP-REASON bb_rsi_reversion: signal_extraction_error" in output, (
            f"SKIP-REASON line naming the skipped strategy missing:\n{output}"
        )
        assert "TOURNAMENT_PARTIAL_FAIL" in output, (
            f"partial-fail summary missing:\n{output}"
        )
        assert "TOURNAMENT_OK rows=" not in output, (
            f"false green: TOURNAMENT_OK summary printed despite skips:\n{output}"
        )
        # Evidence still lands: the JSON artifact exists and carries the
        # producer's row.
        import json

        payload = json.loads(out.read_text())
        assert len(payload["rows"]) == 1
        assert payload["rows"][0]["strategy_id"] == "srmr_plus"

    def test_seam_partial_with_unknown_id_gets_never_executed_line(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A requested id absent from run_meta gets its own SKIP-REASON
        'never executed' line (CLI-seam pin)."""

        class FakeHarness:
            source = "fake-harness"

            def __init__(self, **_kw):
                pass

            def run(self):
                row = ScorecardRow(
                    strategy_id="srmr_plus", symbol="XAUUSD",
                    timeframe="H1", return_pct=0.4, max_dd_pct=-0.2,
                    daily_dd_breaches=0, total_dd_breaches=0,
                    trade_count=2, source="fake",
                )
                sc = Scorecard(rows=[row])
                sc.meta = {
                    "run_meta": {
                        "srmr_plus": {"signals": 3, "trades": 2,
                                      "skipped": False},
                        "bb_rsi_reversion": {
                            "signals": 0, "trades": 0, "skipped": True,
                            "reason": "no_signals", "bars_processed": 120,
                            "error": "produced 0 signals",
                        },
                    }
                }
                return sc

        import scripts.run_tournament as cli_mod

        monkeypatch.setattr(cli_mod, "TournamentHarness", FakeHarness)
        code = _run_cli(
            monkeypatch,
            capsys,
            [
                "--strategies", "srmr_plus", "bb_rsi_reversion", "ghost_id",
                "--window", "2024-01-01:2024-01-05",
                "--output", str(tmp_path / "seam_partial.json"),
            ],
        )
        output = _run_cli.last_output  # type: ignore[attr-defined]
        assert code == 1
        assert "SKIP-REASON bb_rsi_reversion: no_signals" in output
        assert "SKIP-REASON ghost_id: no run_meta entry" in output
        assert "TOURNAMENT_PARTIAL_FAIL" in output


# ── zero-candidates: per-item reason lines (82d33f73 guard extended) ─────


class TestZeroCandidatesPerItemLines:
    def test_zero_rows_exits_1_with_line_per_requested_strategy(
        self,
        no_signal_db: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Both default strategies skip on the 60-bar fixture -> rows=0 ->
        exit 1 with a SKIP-REASON line for EACH requested strategy."""
        code = _run_cli(
            monkeypatch,
            capsys,
            [
                "--strategies", "srmr_plus", "bb_rsi_reversion",
                "--symbol", "XAUUSD",
                "--timeframe", "H1",
                "--window", "2024-01-01:2024-01-03",
                "--db-path", str(no_signal_db),
                "--output", str(tmp_path / "empty.json"),
            ],
        )
        output = _run_cli.last_output  # type: ignore[attr-defined]
        assert code == 1, f"zero-candidates must exit 1; got {code}"
        assert "FATAL: scorecard is empty" in output
        assert "SKIP-REASON srmr_plus:" in output, output
        assert "SKIP-REASON bb_rsi_reversion:" in output, output


# ── missing-artifacts guard ──────────────────────────────────────────────


class TestMissingArtifactGuard:
    def test_suppressed_artifact_write_exits_nonzero(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """If the scorecard JSON fails to materialise, the run must not
        report green (exit 1 + artifact FATAL)."""

        class FakeHarness:
            source = "fake-harness"

            def __init__(self, **_kw):
                pass

            def run(self):
                row = ScorecardRow(
                    strategy_id="srmr_plus", symbol="XAUUSD",
                    timeframe="H1", return_pct=0.4, max_dd_pct=-0.2,
                    daily_dd_breaches=0, total_dd_breaches=0,
                    trade_count=2, source="fake",
                )
                sc = Scorecard(rows=[row])
                sc.meta = {"run_meta": {}}
                return sc

        import scripts.run_tournament as cli_mod
        import pathlib

        monkeypatch.setattr(cli_mod, "TournamentHarness", FakeHarness)

        real_write_text = pathlib.Path.write_text

        def silent_noop(self, data, encoding=None, **_kw):  # noqa: ANN001
            if str(self).endswith("suppressed.json"):
                return len(data)  # pretend success, write nothing
            return real_write_text(self, data, encoding=encoding, **_kw)

        monkeypatch.setattr(pathlib.Path, "write_text", silent_noop)
        code = _run_cli(
            monkeypatch,
            capsys,
            [
                "--strategies", "srmr_plus",
                "--window", "2024-01-01:2024-01-05",
                "--output", str(tmp_path / "suppressed.json"),
            ],
        )
        output = _run_cli.last_output  # type: ignore[attr-defined]
        assert code == 1, f"missing artifact must exit 1; got {code}"
        assert "scorecard artifact missing or invalid" in output, output
        assert "TOURNAMENT_OK" not in output, output


# ── green path stays green ───────────────────────────────────────────────


class TestGreenPathUnaffected:
    def test_all_strategies_produce_rows_exits_zero(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Every requested strategy produced rows -> exit 0, TOURNAMENT_OK,
        and NO SKIP-REASON lines anywhere (guard must not over-fire)."""

        class FakeHarness:
            source = "fake-harness"

            def __init__(self, **_kw):
                pass

            def run(self):
                rows = [
                    ScorecardRow(
                        strategy_id=sid, symbol="XAUUSD", timeframe="H1",
                        return_pct=0.5, max_dd_pct=-0.1,
                        daily_dd_breaches=0, total_dd_breaches=0,
                        trade_count=3, source="fake",
                    )
                    for sid in ("srmr_plus", "bb_rsi_reversion")
                ]
                sc = Scorecard(rows=rows)
                sc.meta = {
                    "run_meta": {
                        sid: {"signals": 5, "trades": 3, "skipped": False}
                        for sid in ("srmr_plus", "bb_rsi_reversion")
                    }
                }
                return sc

        import scripts.run_tournament as cli_mod

        monkeypatch.setattr(cli_mod, "TournamentHarness", FakeHarness)
        code = _run_cli(
            monkeypatch,
            capsys,
            [
                "--strategies", "srmr_plus", "bb_rsi_reversion",
                "--window", "2024-01-01:2024-01-05",
                "--output", str(tmp_path / "green.json"),
            ],
        )
        output = _run_cli.last_output  # type: ignore[attr-defined]
        assert code == 0, f"green path must exit 0; got {code}\n{output}"
        assert "TOURNAMENT_OK rows=2" in output, output
        assert "SKIP-REASON" not in output, output
        assert "TOURNAMENT_PARTIAL_FAIL" not in output, output
