"""Parallel-vs-sequential scorecard BYTE parity — card 4ce3261c (sha256 pin).

Pins AC2: a ``run(workers=N)`` scorecard is BYTE-IDENTICAL to the
sequential ``run()`` scorecard over the same roster and the same bar
window — same rows in the same order, same run_meta including every
per-strategy skip reason, same harness_meta.

Parity contract (modeled on the existing tournament smoke-parity pattern,
``test_harness_runs_are_byte_identical`` in
``tests/tournament/test_scorecard_golden_parity.py``, hardened with the
card's sha256 pin):

* The SAME deterministic synthetic DuckDB (the golden-parity generator:
  360 USDJPY H1 bars → ``ttc_xauusd`` + ``dc-rsi-v5`` trade, 18 ids land
  as ``no_signals`` skips — the mixed row/skip surface) feeds BOTH modes,
  so the run-local ``source`` path is shared and NO normalization is
  needed: the rendered JSON payloads must be byte-equal outright.
* The pin is the sha256 digest: ``sha256(sequential) == sha256(parallel)``,
  asserted alongside raw byte equality, plus run-to-run determinism of
  each mode (two sequential renders equal; two parallel renders equal).
* Structure is asserted explicitly (row order = ``STRATEGY_CLASS_MAP``
  order; run_meta covers all 20 ids with exact skip reasons) so a parity
  failure names what drifted, not just that a digest moved.
* End-to-end: the CLI artifact written by ``scripts/run_tournament.py``
  with ``--workers`` is byte-identical to the sequential CLI artifact,
  with identical exit codes (partial-skip guard preserved — AC3).

Run via (HR5 — never bare pytest)::

    CPU_GUARD_AGENT=riko TEST_SCOPE_PY_PYTEST=<venv pytest> bash \\
        scripts/run_test_scope.sh tests/tournament/test_harness_parallel.py \\
        tests/tournament/test_scorecard_parity_parallel.py

All runs set ``AYUMI_DISABLE_DB_PERSIST=1`` where the CLI is exercised so
tests never touch the production scorecard DB; bar sources are synthetic
DuckDB files in pytest tmp dirs (hermetic, gateway-only).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import sys
from pathlib import Path

import duckdb
import pytest

# Ensure harness + scripts imports resolve (mirrors pytest.ini pythonpath
# and the header of tests/tournament/test_smoke_fail_loud_guard.py).
_REPO = Path(__file__).resolve().parents[2]
for _p in (
    str(_REPO / "src"),
    str(_REPO / "src" / "forex_bot"),
    str(_REPO / "scripts"),
):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tournament import STRATEGY_CLASS_MAP, TournamentHarness  # noqa: E402
from tournament.scorecard import render_scorecard_json  # noqa: E402


# ── Deterministic bar source (golden-parity generator) ───────────────────


def _make_synthetic_duckdb(db_path: Path, n_bars: int = 360) -> None:
    """Deterministic synthetic USDJPY H1 bars — identical to the golden
    parity generator (``test_scorecard_golden_parity.py``)."""
    con = duckdb.connect(str(db_path))
    try:
        con.execute(
            "CREATE TABLE bars (symbol VARCHAR, timeframe VARCHAR, timestamp_utc BIGINT, "
            "open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE, volume BIGINT, spread_pips DOUBLE)"
        )
        anchor = dt.datetime(2024, 6, 3, tzinfo=dt.timezone.utc)
        base = int(anchor.timestamp())
        rows = []
        price = 150.0
        for i in range(n_bars):
            wave = (i % 12) - 6
            price = price + wave * 0.05
            o = price
            c = price + wave * 0.02
            h = max(o, c) + 0.08
            el = min(o, c) - 0.08
            rows.append(("USDJPY", "H1", base + i * 3600, o, h, el, c, 1000, 1.2))
        con.executemany("INSERT INTO bars VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
    finally:
        con.close()


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _render(
    ids: list[str],
    db: Path,
    workers: int | None,
    *,
    start_date: str | None = None,
    end_date: str | None = None,
) -> tuple[str, str]:
    """One harness run over ``ids``, rendered + digested.

    ``workers=None`` is the historical sequential path; ``workers>=2`` is
    the card 4ce3261c fork-pool path.  ``start_date``/``end_date`` feed
    the harness window (must match the CLI ``--window`` when artifacts
    are compared cross-level, since the window lands verbatim in
    ``harness_meta``).
    """
    sc = TournamentHarness(
        strategy_ids=list(ids),
        db_path=db,
        start_date=start_date,
        end_date=end_date,
    ).run(workers=workers)
    raw = render_scorecard_json(sc, include_meta=True)
    return raw, _sha256(raw)


#: The full registered roster — the parity surface covers every id:
#: 2 trading rows + 18 deterministic ``no_signals`` skip entries.
ALL_IDS = list(STRATEGY_CLASS_MAP)


@pytest.fixture(scope="module")
def parity_db(tmp_path_factory: pytest.TempPathFactory) -> Path:
    db = tmp_path_factory.mktemp("parity_4ce3261c") / "parity.duckdb"
    _make_synthetic_duckdb(db)
    return db


@pytest.fixture(scope="module")
def seq_artifact(parity_db: Path) -> dict:
    raw, digest = _render(ALL_IDS, parity_db, workers=None)
    return {"raw": raw, "sha256": digest}


@pytest.fixture(scope="module")
def par_artifact(parity_db: Path) -> dict:
    raw, digest = _render(ALL_IDS, parity_db, workers=4)
    return {"raw": raw, "sha256": digest}


# ── The sha256-pinned parity (AC2) ───────────────────────────────────────


def test_roster_covers_every_registered_id() -> None:
    """Roster honesty first: the parity surface is the FULL registry."""
    assert len(ALL_IDS) == 20
    assert ALL_IDS == list(STRATEGY_CLASS_MAP)


def test_parallel_sha256_pinned_to_sequential(
    seq_artifact: dict, par_artifact: dict
) -> None:
    """AC2 core pin: parallel digest == sequential digest, bytes equal.

    Both modes ran the SAME roster over the SAME synthetic db, so the
    run-local ``source`` field is shared and the payloads must match
    byte-for-byte — no normalization, no whitelist.
    """
    assert par_artifact["sha256"] == seq_artifact["sha256"], (
        "parallel scorecard sha256 drifted from the sequential pin — "
        f"sequential={seq_artifact['sha256']} parallel={par_artifact['sha256']}"
    )
    assert par_artifact["raw"] == seq_artifact["raw"]


def test_sequential_reference_is_run_to_run_deterministic(
    parity_db: Path, seq_artifact: dict
) -> None:
    """A second sequential run reproduces the pinned digest exactly."""
    raw, digest = _render(ALL_IDS, parity_db, workers=None)
    assert digest == seq_artifact["sha256"]
    assert raw == seq_artifact["raw"]


def test_parallel_is_run_to_run_deterministic(
    parity_db: Path, par_artifact: dict
) -> None:
    """A second parallel run reproduces the pinned digest exactly.

    Fork scheduling must never leak into the artifact: different worker
    pool timing, same bytes.
    """
    raw, digest = _render(ALL_IDS, parity_db, workers=4)
    assert digest == par_artifact["sha256"]
    assert raw == par_artifact["raw"]


# ── Structural pins (readable failure surface for the byte pin) ──────────


def test_row_order_and_run_meta_structure_identical(
    seq_artifact: dict, par_artifact: dict
) -> None:
    """Rows in strategy_ids order; every id present with the same story."""
    seq = json.loads(seq_artifact["raw"])
    par = json.loads(par_artifact["raw"])

    seq_order = [r["strategy_id"] for r in seq["rows"]]
    par_order = [r["strategy_id"] for r in par["rows"]]
    assert seq_order == par_order == ["ttc_xauusd", "dc-rsi-v5"]

    assert set(seq["meta"]["run_meta"]) == set(ALL_IDS)
    assert par["meta"]["run_meta"] == seq["meta"]["run_meta"]

    for sid in ALL_IDS:
        rm = par["meta"]["run_meta"][sid]
        if sid in {"ttc_xauusd", "dc-rsi-v5"}:
            assert rm["skipped"] is False
            assert rm["signals"] > 0 and rm["trades"] > 0
        else:
            assert rm["skipped"] is True
            assert rm["reason"] == "no_signals"
            assert rm["bars_processed"] == 360
            assert rm["signals"] == 0 and rm["trades"] == 0

    # Per-strategy skip reasons (the AC2 "same run_meta" clause, explicit):
    # the 18 casualties carry the exact harness skip template.
    for sid in set(ALL_IDS) - {"ttc_xauusd", "dc-rsi-v5"}:
        assert par["meta"]["run_meta"][sid]["error"] == (
            f"strategy '{sid}' produced 0 signals on USDJPY/H1 window "
            f"None..None (bars_processed=360, signals=0)"
        )

    assert par["meta"]["harness_meta"] == seq["meta"]["harness_meta"]
    assert par["meta"]["harness_meta"]["bars_loaded"] == 360
    assert par["columns"] == seq["columns"]


# ── CLI end-to-end: artifact bytes + exit codes (AC2 + AC3) ──────────────


def _cli_argv(db: Path, out: Path, extra: list[str]) -> list[str]:
    return [
        "--strategies", "ttc_xauusd", "dc-rsi-v5", "srmr_plus",
        "bb_rsi_reversion",
        "--symbol", "USDJPY",
        "--timeframe", "H1",
        "--window", "2024-06-03:2024-06-17",
        "--db-path", str(db),
        "--output", str(out),
        *extra,
    ]


def test_cli_parallel_artifact_bytes_and_exit_code_parity(
    parity_db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Through scripts/run_tournament.py: --workers artifact == sequential.

    Covers AC2 end-to-end (the file the CLI writes is byte-identical) and
    AC3 (identical exit codes: this 4-id roster has 2 rows + 2 skips, so
    BOTH modes hit the card e4e9ffb8 partial-skip guard and exit 1 with
    the same SKIP-REASON lines).  Also covers the bare ``--workers`` auto
    default (gateway cap min(#strategies, 6) → 4 workers on this roster).

    DB persistence is disabled (AYUMI_DISABLE_DB_PERSIST=1) — tests never
    touch the production scorecard DB.
    """
    import scripts.run_tournament as cli  # type: ignore[import-not-found]

    monkeypatch.setenv("AYUMI_DISABLE_DB_PERSIST", "1")

    out_seq = tmp_path / "scorecard_seq.json"
    out_par = tmp_path / "scorecard_par.json"
    out_auto = tmp_path / "scorecard_auto.json"

    code_seq = cli.main(_cli_argv(parity_db, out_seq, []))
    code_par = cli.main(_cli_argv(parity_db, out_par, ["--workers", "3"]))
    code_auto = cli.main(_cli_argv(parity_db, out_auto, ["--workers"]))

    # AC3: identical exit codes through every path (partial-skip → 1).
    assert code_seq == code_par == code_auto == 1

    # AC2: the artifact the operator consumes is byte-identical.
    raw_seq = out_seq.read_text(encoding="utf-8")
    raw_par = out_par.read_text(encoding="utf-8")
    raw_auto = out_auto.read_text(encoding="utf-8")
    assert raw_par == raw_seq
    assert raw_auto == raw_seq
    # And the rendered artifact equals the harness-level parity surface
    # restricted to this roster (same generator, same window, same ids).
    harness_raw, _ = _render(
        ["ttc_xauusd", "dc-rsi-v5", "srmr_plus", "bb_rsi_reversion"],
        parity_db,
        workers=None,
        start_date="2024-06-03",
        end_date="2024-06-17",
    )
    assert raw_seq == harness_raw

    # Stream-level comparison via a fresh sequential/parallel pair: stdout
    # must be byte-identical once the run-local output directory is
    # normalized (same artifact filename, different subdirs); stderr must
    # carry the same SKIP-REASON lines (order can interleave across
    # workers, so compare as sorted lines).
    import contextlib
    import io

    def _run(argv: list[str]) -> tuple[int, str, str]:
        stdout_buf, stderr_buf = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stderr_buf):
            code = cli.main(argv)
        return code, stdout_buf.getvalue(), stderr_buf.getvalue()

    stdout_run_dir = tmp_path / "stdout_run"
    stdout_run_dir.mkdir()
    shared_out = stdout_run_dir / "scorecard.json"
    code_a, out_a, err_a = _run(_cli_argv(parity_db, shared_out, []))
    code_b, out_b, err_b = _run(
        _cli_argv(parity_db, shared_out, ["--workers", "3"])
    )
    assert code_a == code_b == 1
    normalized_a = out_a.replace(str(tmp_path), "<TMP>")
    normalized_b = out_b.replace(str(tmp_path), "<TMP>")
    assert normalized_a == normalized_b, (
        "CLI stdout drifted between sequential and parallel"
    )
    skip_a = sorted(ln for ln in err_a.splitlines() if "SKIP-REASON" in ln)
    skip_b = sorted(ln for ln in err_b.splitlines() if "SKIP-REASON" in ln)
    assert skip_a == skip_b
    assert any("TOURNAMENT_PARTIAL_FAIL" in ln for ln in err_b.splitlines())
    assert any("TOURNAMENT_OK" not in ln for ln in err_b.splitlines())


def test_cli_workers_one_keeps_sequential_default(
    parity_db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--workers 1 and the omitted flag produce the identical artifact.

    The sequential escape hatch and the historical default share one code
    path — no pool, no byte drift (existing consumers unchanged, AC3).
    """
    import scripts.run_tournament as cli  # type: ignore[import-not-found]

    monkeypatch.setenv("AYUMI_DISABLE_DB_PERSIST", "1")
    out_default = tmp_path / "scorecard_default.json"
    out_w1 = tmp_path / "scorecard_w1.json"

    code_default = cli.main(_cli_argv(parity_db, out_default, []))
    code_w1 = cli.main(_cli_argv(parity_db, out_w1, ["--workers", "1"]))

    assert code_default == code_w1
    assert (
        out_default.read_text(encoding="utf-8")
        == out_w1.read_text(encoding="utf-8")
    )


def test_cli_rejects_workers_with_candidates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """--candidates x --workers is a loud parser error, not a silent mix."""
    import scripts.run_tournament as cli  # type: ignore[import-not-found]

    candidates = tmp_path / "candidates.json"
    candidates.write_text(
        json.dumps(
            [
                {
                    "candidate_id": "c1",
                    "strategy_class": "ttc_xauusd",
                    "params": {},
                    "symbol": "USDJPY",
                    "timeframe": "H1",
                }
            ]
        )
    )
    monkeypatch.setenv("AYUMI_DISABLE_DB_PERSIST", "1")
    with pytest.raises(SystemExit) as excinfo:
        cli.main(
            [
                "--candidates", str(candidates),
                "--window", "2024-06-03:2024-06-17",
                "--workers", "3",
            ]
        )
    assert excinfo.value.code == 2  # argparse parser.error exit code
    assert "mutually exclusive" in capsys.readouterr().err
