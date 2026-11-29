"""Parallel tournament harness tests — card 4ce3261c (``--workers N``, bars-once).

Covers the harness-side parallel surface introduced for card 4ce3261c:

1. GATEWAY-CAP worker sizing: default = ``min(#strategies, 6)`` — a pure
   function of the roster; no machine/node sizing anywhere (gateway caps
   only per the Kaito council Q1 split; ava-worker-local offline).
2. Bars loaded ONCE: ``run(workers=N)`` opens DuckDB exactly once in the
   parent; fork workers inherit the frame copy-on-write and never
   re-read (the Sprint-E multi-day-ETA killer).
3. Parallel row order + run_meta structure match the sequential path
   (full byte parity incl. the sha256 pin lives in
   ``tests/tournament/test_scorecard_parity_parallel.py``).
4. Skip-and-continue survives fork: a strategy raising inside a worker
   is captured as a per-strategy skip entry; the rest of the roster
   still runs (AC3).
5. Loud-exit survives fork: holdout violations raise BEFORE any worker
   spawns; infrastructure failures crossing the process boundary
   propagate (never silently swallowed) (AC3).
6. Per-worker progress lines: tagged ``worker=pidNNNN strategy=...`` and
   wall-clock rate limited inside workers; sequential lines keep the
   exact historical format + cadence (scope item 4).

Test bar source is the deterministic synthetic USDJPY H1 generator from
``tests/tournament/test_scorecard_golden_parity.py`` (360 bars →
``ttc_xauusd`` + ``dc-rsi-v5`` trade; the other registered ids produce
deterministic ``no_signals`` skip entries — the exact mixed row/skip
surface the parallel merge must reproduce).

Run via (HR5 — never bare pytest)::

    CPU_GUARD_AGENT=riko TEST_SCOPE_PY_PYTEST=<venv pytest> bash \\
        scripts/run_test_scope.sh tests/tournament/test_harness_parallel.py \\
        tests/tournament/test_scorecard_parity_parallel.py

All tests are hermetic: synthetic DuckDB bars in pytest tmp dirs only,
no live broker/store, no node runs (gateway caps only).
"""

from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import logging
from pathlib import Path

import duckdb
import pytest

from tournament import STRATEGY_CLASS_MAP, TournamentHarness
from tournament.harness import (
    GATEWAY_WORKER_CAP,
    TournamentHoldoutViolation,
    _parallel_evaluate_strategy_task,
    resolve_default_worker_count,
)
from tournament.scorecard import render_scorecard_json

import tournament.harness as harness_mod


# ── Synthetic bar fixtures (golden-parity generator) ─────────────────────


def _make_synthetic_duckdb(db_path: Path, n_bars: int = 360) -> None:
    """Deterministic synthetic USDJPY H1 bars — identical to the golden
    parity generator (``test_scorecard_golden_parity.py``), so the
    trading/skip roster split is the pinned one: ``ttc_xauusd`` and
    ``dc-rsi-v5`` trade; every other registered id lands in the
    ``no_signals`` skip-and-continue path."""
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


def _make_holdout_duckdb(db_path: Path) -> None:
    """Same generator, plus a holdout-flagged first bar (burnt OOS registry).

    Mirrors ``bars_legacy_v1``-style ``is_holdout`` governance on the live
    ``bars`` table: the loader must refuse the window before any worker
    spawns (card 6050b7f4 m1 semantics, preserved under ``--workers``).
    """
    _make_synthetic_duckdb(db_path)
    con = duckdb.connect(str(db_path))
    try:
        con.execute("ALTER TABLE bars ADD COLUMN is_holdout BOOLEAN DEFAULT FALSE")
        con.execute(
            "UPDATE bars SET is_holdout = TRUE "
            "WHERE timestamp_utc = (SELECT MIN(timestamp_utc) FROM bars)"
        )
    finally:
        con.close()


#: Ids that trade on the synthetic window (golden-evidence split).
TRADING_IDS = ("ttc_xauusd", "dc-rsi-v5")
#: Registered ids that deterministically produce 0 signals → skips.
SKIP_IDS = (
    "srmr_plus",
    "bb_rsi_reversion",
    "momentum_donchian",
    "rsi_threshold",
)
#: Bars for the progress-cadence tests (two 1000-bar boundaries + tail).
LONG_BARS = 2600


@pytest.fixture(scope="module")
def parallel_db(tmp_path_factory: pytest.TempPathFactory) -> Path:
    db = tmp_path_factory.mktemp("parallel_4ce3261c") / "parallel.duckdb"
    _make_synthetic_duckdb(db)
    return db


@pytest.fixture(scope="module")
def long_db(tmp_path_factory: pytest.TempPathFactory) -> Path:
    db = tmp_path_factory.mktemp("parallel_4ce3261c") / "long.duckdb"
    _make_synthetic_duckdb(db, n_bars=LONG_BARS)
    return db


# ── 1. Gateway-cap worker sizing (scope item 1) ──────────────────────────


def test_default_worker_count_gateway_caps() -> None:
    """Default = min(#strategies, GATEWAY_WORKER_CAP) — gateway caps only."""
    assert GATEWAY_WORKER_CAP == 6
    assert resolve_default_worker_count(1) == 1
    assert resolve_default_worker_count(2) == 2
    assert resolve_default_worker_count(4) == 4
    assert resolve_default_worker_count(6) == 6
    assert resolve_default_worker_count(7) == 6
    assert resolve_default_worker_count(20) == 6


def test_default_worker_count_rejects_non_rosters() -> None:
    with pytest.raises(ValueError):
        resolve_default_worker_count(0)
    with pytest.raises(ValueError):
        resolve_default_worker_count(-3)


def test_effective_workers_clamped_to_roster(parallel_db: Path) -> None:
    """``None``/``1`` (and single-strategy rosters) never spawn a pool."""
    harness = TournamentHarness(
        strategy_ids=list(TRADING_IDS), db_path=parallel_db
    )
    assert harness._resolve_effective_workers(None) == 1
    assert harness._resolve_effective_workers(1) == 1
    assert harness._resolve_effective_workers(0) == 1
    assert harness._resolve_effective_workers(8) == 2  # clamped to roster
    single = TournamentHarness(strategy_ids=["ttc_xauusd"], db_path=parallel_db)
    assert single._resolve_effective_workers(6) == 1  # 1-strategy roster


# ── 2. Default/1-worker runs stay on the historical sequential path ──────


def test_default_and_one_worker_stay_sequential(
    monkeypatch: pytest.MonkeyPatch, parallel_db: Path
) -> None:
    """run() and run(workers=1) never engage the pool (existing consumers).

    The task function is replaced with a loud sentinel: if the parallel
    path were entered, the fork children would call it and the run would
    explode instead of returning a scorecard.
    """

    def boom(*_a: object, **_k: object) -> None:
        raise AssertionError("parallel pool engaged for a sequential run")

    monkeypatch.setattr(harness_mod, "_parallel_evaluate_strategy_task", boom)
    ids = list(TRADING_IDS) + ["srmr_plus"]
    sc_default = TournamentHarness(strategy_ids=ids, db_path=parallel_db).run()
    sc_w1 = TournamentHarness(strategy_ids=ids, db_path=parallel_db).run(
        workers=1
    )
    assert (
        render_scorecard_json(sc_default, include_meta=True)
        == render_scorecard_json(sc_w1, include_meta=True)
    )


# ── 3. Bars loaded ONCE — no per-worker DuckDB re-read (scope item 2) ────


def test_bars_loaded_exactly_once_before_workers_spawn(
    monkeypatch: pytest.MonkeyPatch, parallel_db: Path
) -> None:
    """run(workers=N) loads the window exactly once, in the parent.

    The counting wrapper intercepts every loader call: one call proves
    the fork workers inherited the frame (copy-on-write) instead of
    re-opening DuckDB per worker — the bars-once contract.
    """
    calls: list[object] = []
    real_loader = harness_mod.load_bars_for_window

    def counting(*a: object, **k: object):
        calls.append(a)
        return real_loader(*a, **k)  # type: ignore[arg-type]

    monkeypatch.setattr(harness_mod, "load_bars_for_window", counting)
    ids = list(TRADING_IDS) + list(SKIP_IDS)  # 6 strategies, 3 workers
    sc = TournamentHarness(strategy_ids=ids, db_path=parallel_db).run(
        workers=3
    )
    assert len(calls) == 1, (
        f"bars must load exactly once per run, got {len(calls)} loader calls "
        "(a per-worker re-read is the Sprint-E multi-day-ETA killer)"
    )
    assert [r.strategy_id for r in sc.rows] == list(TRADING_IDS)


# ── 4. Parallel row order + run_meta structure (scope item 3) ────────────


def test_parallel_row_order_and_run_meta_structure(parallel_db: Path) -> None:
    """Rows assemble in strategy_ids order; every id lands in run_meta."""
    ids = list(TRADING_IDS) + list(SKIP_IDS)
    sc = TournamentHarness(strategy_ids=ids, db_path=parallel_db).run(
        workers=4
    )
    assert [r.strategy_id for r in sc.rows] == list(TRADING_IDS)
    assert set(sc.meta["run_meta"]) == set(ids)
    for sid in TRADING_IDS:
        rm = sc.meta["run_meta"][sid]
        assert rm["skipped"] is False
        assert rm["signals"] > 0 and rm["trades"] > 0
    for sid in SKIP_IDS:
        rm = sc.meta["run_meta"][sid]
        assert rm["skipped"] is True
        assert rm["reason"] == "no_signals"
        assert rm["signals"] == 0 and rm["trades"] == 0
        assert rm["bars_processed"] == 360
        assert rm["error"] == (
            f"strategy '{sid}' produced 0 signals on USDJPY/H1 window "
            f"None..None (bars_processed=360, signals=0)"
        )
    # Window meta is the parent's single load, surfaced unchanged.
    assert sc.meta["harness_meta"]["bars_loaded"] == 360


# ── 5. Skip-and-continue survives fork (AC3) ─────────────────────────────


def test_skip_and_continue_survives_fork(
    monkeypatch: pytest.MonkeyPatch, parallel_db: Path
) -> None:
    """A worker-side strategy crash is a per-strategy skip, not a run death.

    ``_extract_signals_from_strategy`` is monkeypatched to raise for one
    id; fork children inherit the patched module state, so the crash
    happens INSIDE a worker.  The parallel run must record the same
    skip-and-continue entries as the sequential run under the same patch.
    """
    real_extract = harness_mod._extract_signals_from_strategy

    def selective(strategy_id, df, *, symbol=None, param_overrides=None):
        if strategy_id == "dc-rsi-v5":
            raise RuntimeError("forced worker-side casualty (card 4ce3261c)")
        return real_extract(
            strategy_id, df, symbol=symbol, param_overrides=param_overrides
        )

    monkeypatch.setattr(
        harness_mod, "_extract_signals_from_strategy", selective
    )
    ids = list(TRADING_IDS) + ["srmr_plus"]

    sc_par = TournamentHarness(strategy_ids=ids, db_path=parallel_db).run(
        workers=2
    )
    sc_seq = TournamentHarness(strategy_ids=ids, db_path=parallel_db).run()

    assert [r.strategy_id for r in sc_par.rows] == ["ttc_xauusd"]
    rm = sc_par.meta["run_meta"]["dc-rsi-v5"]
    assert rm["skipped"] is True
    assert rm["reason"] == "signal_extraction_error"
    assert "forced worker-side casualty" in rm["error"]
    # Byte-identical skip bookkeeping vs the sequential path (same patch).
    assert sc_par.meta["run_meta"] == sc_seq.meta["run_meta"]


# ── 6. Loud-exit semantics survive fork (AC3) ────────────────────────────


def test_holdout_violation_raises_before_workers_spawn(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Burnt-OOS overlap refuses the run BEFORE any worker spawns."""
    db = tmp_path / "holdout.duckdb"
    _make_holdout_duckdb(db)

    def boom(*_a: object, **_k: object) -> None:
        raise AssertionError("workers spawned despite holdout violation")

    monkeypatch.setattr(harness_mod, "_parallel_evaluate_strategy_task", boom)
    with pytest.raises(TournamentHoldoutViolation):
        TournamentHarness(strategy_ids=["ttc_xauusd"], db_path=db).run(
            workers=4
        )


def test_worker_infra_failure_propagates_loud(
    monkeypatch: pytest.MonkeyPatch, parallel_db: Path
) -> None:
    """A result that cannot cross the process boundary fails the run loudly.

    The per-strategy skip path catches strategy errors; infrastructure
    failures (here: an unpicklable run_meta entry injected at the
    worker's result boundary) must NEVER be swallowed into a silent
    partial scorecard — the exception propagates out of run().
    """
    real_eval = harness_mod.TournamentHarness._evaluate_single_strategy

    def poisoned(self, strategy_id, df):  # type: ignore[no-untyped-def]
        entry, row = real_eval(self, strategy_id, df)
        if strategy_id == "ttc_xauusd":
            entry = dict(entry)
            entry["unpicklable"] = lambda: None  # cannot pickle a lambda
        return entry, row

    monkeypatch.setattr(
        harness_mod.TournamentHarness,
        "_evaluate_single_strategy",
        poisoned,
    )
    with pytest.raises(Exception) as excinfo:  # noqa: PT011 — any loud failure
        TournamentHarness(
            strategy_ids=list(TRADING_IDS), db_path=parallel_db
        ).run(workers=2)
    # The loud path is an infra failure class, not a strategy skip.
    assert "forced worker-side casualty" not in str(excinfo.value)


# ── 7. Progress lines: tagged, rate limited; sequential unchanged ────────


@contextlib.contextmanager
def _captured_worker_progress_log(path: Path):
    """Attach a real file handler to the harness logger across a fork run.

    Fork children inherit this handler, so worker-side progress lines
    land in ``path`` (caplog cannot see child-process records — they
    live in the child's copy of the log buffers).
    """
    lg = logging.getLogger("ayumi.tournament.harness")
    handler = logging.FileHandler(path)
    handler.setLevel(logging.INFO)
    old_level = lg.level
    lg.addHandler(handler)
    lg.setLevel(logging.INFO)
    try:
        yield path
    finally:
        lg.removeHandler(handler)
        lg.setLevel(old_level)
        handler.close()


def _progress_lines(text: str) -> list[str]:
    return [
        ln for ln in text.splitlines() if "[tournament.harness] progress" in ln
    ]


def test_sequential_progress_lines_keep_historical_format(
    long_db: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """No workers: the exact historical line format + 1000-bar cadence."""
    with caplog.at_level(
        logging.INFO, logger="ayumi.tournament.harness"
    ):
        TournamentHarness(strategy_ids=["ttc_xauusd"], db_path=long_db).run()
    lines = [
        r.getMessage()
        for r in caplog.records
        if "[tournament.harness] progress" in r.getMessage()
    ]
    assert len(lines) == 2  # bars 1000 and 2000 of 2600
    for ln in lines:
        assert ln.startswith(
            "[tournament.harness] progress strategy=ttc_xauusd bars_processed="
        )
        assert "worker=" not in ln  # historical format carries no worker tag
    assert "bars_processed=1000" in lines[0]
    assert "bars_processed=2000" in lines[1]


def test_worker_progress_lines_tagged_by_strategy(
    long_db: Path, tmp_path: Path
) -> None:
    """Fork workers emit ``worker=pidNNNN strategy=...`` progress lines."""
    log_path = tmp_path / "worker_progress.log"
    with _captured_worker_progress_log(log_path):
        TournamentHarness(
            strategy_ids=list(TRADING_IDS), db_path=long_db
        ).run(workers=2)
    lines = _progress_lines(log_path.read_text(encoding="utf-8"))
    assert lines, "no progress lines captured from fork workers"
    per_strategy: dict[str, int] = {}
    for ln in lines:
        assert "worker=pid" in ln, f"untagged worker progress line: {ln}"
        assert "strategy=" in ln
        sid = ln.split("strategy=")[1].split(maxsplit=1)[0]
        per_strategy[sid] = per_strategy.get(sid, 0) + 1
    assert set(per_strategy) == set(TRADING_IDS)


def test_worker_progress_rate_limited_by_default(
    long_db: Path, tmp_path: Path
) -> None:
    """Wall-clock floor: fast runs emit ONE cadence line per strategy.

    Both strategies cross the 1000- and 2000-bar boundaries well inside
    the 30s floor, so the second boundary is suppressed — the outside-
    trading-hours spam guard (scope item 4).  Sequential cadence is NOT
    gated (pinned by the historical-format test above).
    """
    assert harness_mod._PROGRESS_MIN_INTERVAL_SECONDS >= 1.0
    log_path = tmp_path / "rate_limited.log"
    with _captured_worker_progress_log(log_path):
        TournamentHarness(
            strategy_ids=list(TRADING_IDS), db_path=long_db
        ).run(workers=2)
    per_strategy: dict[str, int] = {}
    for ln in _progress_lines(log_path.read_text(encoding="utf-8")):
        sid = ln.split("strategy=")[1].split(maxsplit=1)[0]
        per_strategy[sid] = per_strategy.get(sid, 0) + 1
    assert per_strategy == {sid: 1 for sid in TRADING_IDS}


def test_worker_progress_rate_limit_floor_zero_emits_all_boundaries(
    monkeypatch: pytest.MonkeyPatch, long_db: Path, tmp_path: Path
) -> None:
    """Floor 0.0 disables the wall-clock gate → every 1000-bar boundary logs.

    Pins that the gate (not the cadence) is what suppressed lines in the
    default-floor test.  The monkeypatched constant propagates to the
    fork children through the inherited module state.
    """
    monkeypatch.setattr(
        harness_mod, "_PROGRESS_MIN_INTERVAL_SECONDS", 0.0
    )
    log_path = tmp_path / "ungated.log"
    with _captured_worker_progress_log(log_path):
        TournamentHarness(
            strategy_ids=list(TRADING_IDS), db_path=long_db
        ).run(workers=2)
    per_strategy: dict[str, int] = {}
    for ln in _progress_lines(log_path.read_text(encoding="utf-8")):
        sid = ln.split("strategy=")[1].split(maxsplit=1)[0]
        per_strategy[sid] = per_strategy.get(sid, 0) + 1
    assert per_strategy == {sid: 2 for sid in TRADING_IDS}  # bars 1000 + 2000


# ── 8. Roster honesty ────────────────────────────────────────────────────


def test_roster_split_assumptions_are_current(parallel_db: Path) -> None:
    """The trading/skip split this file pins matches the live registry.

    If STRATEGY_CLASS_MAP grows or the synthetic-window behavior changes,
    this fails FIRST with a clear roster message instead of a confusing
    parity failure downstream.
    """
    assert len(STRATEGY_CLASS_MAP) == 20
    ids = list(STRATEGY_CLASS_MAP)
    sc = TournamentHarness(strategy_ids=ids, db_path=parallel_db).run(
        workers=4
    )
    row_ids = {r.strategy_id for r in sc.rows}
    assert row_ids == set(TRADING_IDS)
    skipped = {
        sid for sid, rm in sc.meta["run_meta"].items() if rm.get("skipped")
    }
    assert skipped == set(ids) - set(TRADING_IDS)
    # sha256 sanity: the parallel surface renders stably (full cross-mode
    # pin lives in test_scorecard_parity_parallel.py).
    digest = hashlib.sha256(
        render_scorecard_json(sc, include_meta=True).encode()
    ).hexdigest()
    assert len(digest) == 64


# Reference the pool entry point so a rename fails here, loudly, first.
def test_worker_task_symbol_is_stable() -> None:
    assert callable(_parallel_evaluate_strategy_task)
    assert harness_mod._PARALLEL_EVAL_CONTEXT is None  # never leaks between runs
    assert harness_mod._PARALLEL_WORKER_TAG == ""  # sequential tag default
