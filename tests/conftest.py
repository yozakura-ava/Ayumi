"""Tests conftest — standard fixtures and path setup.

Backtest stub isolation is now centralized here instead of duplicated in
individual test files. The previous per-file cleanup fixtures from
BQ-37e1f69e have been superseded by the autouse ``_isolate_backtest_stub``
fixture and the ``pytest_pycollect_makemodule`` hook below.
"""

import threading
import weakref
import sys
from pathlib import Path

import pytest

# ---------------------------------------------------------------------------
# Hermetic collector seam (card 14fea817, child A)
# ---------------------------------------------------------------------------
# The live collector daemon (AYUMI_COLLECTOR=1) runs on the build host, so
# the /proc scan inside ``data.backfill.ensure_no_live_collector`` always sees
# it. Two cooperating pieces:
#
#   * source seam  — ``AYUMI_TEST_HERMETIC=1`` relaxes ONLY the other-uid
#     live-process detection inside ``ensure_no_live_collector``. The
#     in-process check (AYUMI_COLLECTOR=1 in THIS process) still raises, and
#     with the flag unset the guard stays fully fail-closed.
#   * test seam    — ``skip_if_live_collector_present()`` below turns a
#     host-dependent precondition into an explicit pytest skip with a
#     reason, instead of a failure or an unhandled CollectorLiveError.
#
# Both helpers are importable from test modules:
#     from tests.conftest import skip_if_live_collector_present
HERMETIC_ENV_FLAG = "AYUMI_TEST_HERMETIC"


def hermetic_mode_enabled() -> bool:
    """True when the hermetic test seam (AYUMI_TEST_HERMETIC=1) is active."""
    import os as _os_env

    return _os_env.environ.get(HERMETIC_ENV_FLAG, "0") == "1"


def live_collector_pids() -> list[int]:
    """PIDs of other same-uid processes running with AYUMI_COLLECTOR=1.

    Thin wrapper over the source seam so tests can monkeypatch either
    ``tests.conftest.live_collector_pids`` or the source helper.
    """
    from data.backfill import live_collector_pids as _source_pids

    return _source_pids()


def skip_if_live_collector_present(reason: str = "") -> None:
    """Skip the calling test when a live collector owns the shared feed.

    Active only under the hermetic seam (AYUMI_TEST_HERMETIC=1). Without the
    flag this is a no-op, so the default stays fail-closed: a live collector
    makes the test fail loudly rather than silently skip.

    The skip reason always names the offending PIDs so the skipped state is
    self-explanatory in the pytest report.
    """
    if not hermetic_mode_enabled():
        return
    pids = live_collector_pids()
    if not pids:
        return
    detail = f"live collector owns the shared feed on this host (pids={pids})"
    pytest.skip(f"{detail}{': ' + reason if reason else ''}")

# Card 751c5268 follow-up (PR #19 CI): before ANY test (or collection-time
# import) can first-import ``data.trading_db``, point its module-level
# ``_DB_PATH`` resolution at a session scratch file. The per-test autouse
# pin below re-points per test; this covers imports that happen between
# sessions/tests (collection, module import order) so the repo
# ``data/trading.db`` default is never materialized inside pytest.
import os
import tempfile

os.environ["TRADING_DB_PATH"] = os.environ.get("TRADING_DB_PATH") or os.path.join(
    tempfile.gettempdir(), "ayumi_pytest_trading.db"
)

# PR #19 CI follow-up 2 (card 751c5268, CI run 46501199426): the session
# scratch path is created ONCE here, under the SYSTEM temp root — never
# under pytest's basetemp (/tmp/pytest-of-runner/...). The previous
# teardown called ``tmp_path_factory.mktemp("trading_db_scratch")`` per
# test; pytest's make_numbered_dir performs cwd-dependent path resolution
# (and enumerates basetemp entries), so tests that deliberately break or
# delete cwd (tests/unit/test_signal_stats_cwd_hardening.py) made that
# teardown mktemp raise (FileNotFoundError 'cwd deleted' / numbered-dir
# exhaustion), cascading ERRORs into neighbouring tests. The teardown
# below is now pure assignment and cannot fail. Nothing here is ever
# rmtree'd by us.
_SESSION_SCRATCH_DIR = tempfile.mkdtemp(prefix="ayumi-test-trading-db-")
_SESSION_SCRATCH_DB = os.path.join(_SESSION_SCRATCH_DIR, "trading.db")


@pytest.fixture(autouse=True)
def _no_db_persist_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """Card ad7f1c7e: the tournament CLI persists scorecards to TimescaleDB
    (fail-loud by contract).  Tests must not depend on a live DB, so persistence
    is explicitly disabled suite-wide; tests/test_stats_persistence.py re-enables
    it in its own fixtures to exercise the real writer."""
    monkeypatch.setenv("AYUMI_DISABLE_DB_PERSIST", "1")


# Autouse safety net (card 84df1bcc): fail any test that writes under
# <repo>/data/. Snapshots mtime/size of every file under data/ before the
# test body and compares after yield. Any modified, created, or deleted
# file under data/ causes ``pytest.fail`` so unisolated test writes never
# reach production state. Tests that legitimately need to write under
# data/ must use ``tmp_path`` (the path is captured per-test by pytest
# and is not under the repo tree).
_REPO_ROOT = Path(__file__).resolve().parent.parent

# Card bad1fb7b (xdist cross-worker race): the negative-probe test in
# tests/unit/risk/test_risk_lifecycle.py holds a real probe file under
# <repo>/data/ for its body window. Under pytest-xdist, OTHER worker
# processes' guard snapshots/teardown rescans observed that probe and
# failed an innocent neighbour. Fix: cross-process flock handshake on a
# repo-root lock file (never under data/, so the guard itself does not
# see it). Guard critical sections (snapshot, rescan) take EXCLUSIVE
# locks; the probe window takes a SHARED lock, so concurrent probe
# windows coexist while every guard scan waits until no probe window is
# open. Exclusive sections are short and NEVER held across ``yield``,
# so no deadlock is possible.
import fcntl

_PYTEST_DATA_GUARD_LOCK = _REPO_ROOT / ".pytest_data_guard.lock"


def _data_guard_flock(mode: int):
    """Open the repo-root guard lock file and take a blocking flock.

    Returns the open file handle; the caller MUST release with
    ``fcntl.flock(fh.fileno(), fcntl.LOCK_UN)`` and close it. Small
    helper shared by the autouse guard fixture (EXCLUSIVE) and the
    negative-probe test (SHARED).
    """
    fh = open(_PYTEST_DATA_GUARD_LOCK, "a+")
    try:
        fcntl.flock(fh.fileno(), mode)
    except BaseException:
        fh.close()
        raise
    return fh


def _data_guard_unlock(fh) -> None:
    """Release and close a handle from :func:`_data_guard_flock`."""
    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    fh.close()


# ---------------------------------------------------------------------------
# Per-test cwd + os.environ isolation (card 751c5268)
# ---------------------------------------------------------------------------
# Order/timing flakes in CI were traced to cwd/env leakage between tests
# (ambient PATH entering an env fingerprint set; relative-path writes
# landing under repo data/ depending on suite order). This fixture is
# RESTORE-ONLY: it never chdirs for the session, it snapshots cwd and
# os.environ before each test and restores both afterwards, so a test
# that chdirs or mutates the environment cannot leak into its neighbours.
import os as _os


@pytest.fixture(autouse=True)
def _restore_cwd_env():
    """Snapshot cwd + os.environ before each test; restore both after."""
    prev_cwd = _os.getcwd()
    prev_env = dict(_os.environ)
    yield
    _os.chdir(prev_cwd)
    _os.environ.clear()
    _os.environ.update(prev_env)


@pytest.fixture(autouse=True)
def _pin_trading_db_path(tmp_path):
    """Card 751c5268: no unit test may write the production trading.db.

    ``data/trading_db.py`` resolves ``_DB_PATH`` from ``TRADING_DB_PATH``
    at import time and defaults to the absolute ``<repo>/data/trading.db``;
    whichever test first imports the module fixes that path for the whole
    suite, so any later test that reaches ``insert_closed_trade`` (e.g.
    building a real ``ForwardTestEngine``) silently creates the production
    DB — the observed PR #16 teardown ERROR. Set the env var AND re-point
    the already-imported module attribute (if any) to this test's tmp_path.
    Tests that deliberately exercise ``data.trading_db`` re-point
    ``_DB_PATH`` themselves, which overrides this pin inside the test.

    Follow-up (card 751c5268, PR #19 CI): the value the LIVE module keeps
    between/after tests must NEVER be the repo path. Background threads can
    outlive a test (engine timeout sweeper / close paths) and call
    ``insert_closed_trade`` AFTER this fixture's teardown — if teardown
    restored ``<repo>/data/trading.db``, that late write creates the repo
    db and the data-guard blames whichever innocent test runs next (the
    observed ``test_init_captures_strategy_init_monotonic`` ERROR in CI).
    So teardown re-points the live module attribute to a session-scoped
    scratch path instead of restoring the repo default, and the env var is
    set for the whole session at conftest import time so any
    ``importlib.reload`` between tests also resolves to scratch, never the
    repo. Tests that assert the default-resolution STRING re-import with
    their own env handling and are unaffected (they only read ``_DB_PATH``,
    never connect).

    We deliberately do NOT use ``monkeypatch`` for the module attribute:
    its undo would restore the repo path after our safe re-point.
    """
    import os
    import sys

    db_path = tmp_path / "trading.db"
    old_env = os.environ.get("TRADING_DB_PATH")
    os.environ["TRADING_DB_PATH"] = str(db_path)
    trading_db = sys.modules.get("data.trading_db")
    if trading_db is not None:
        trading_db._DB_PATH = db_path
    try:
        yield
    finally:
        # PR #19 CI follow-up 2: pure assignment to the conftest-import-time
        # session scratch (system temp root, OUTSIDE pytest basetemp). No
        # tmp_path_factory call here — see _SESSION_SCRATCH_DB above for
        # the failure mechanism this replaces.
        os.environ["TRADING_DB_PATH"] = _SESSION_SCRATCH_DB
        if trading_db is not None:
            trading_db._DB_PATH = _SESSION_SCRATCH_DB


# ---------------------------------------------------------------------------
# Blend position-context store isolation (card c921e1d8)
# ---------------------------------------------------------------------------
# Card 54a2457e gave BlendForwardTestRunner a durable position_id → entry-
# context JSONL store. Its resolution order is config['position_context_path']
# → env BLEND_POSITION_CONTEXT_PATH → the repo-relative default
# ``data/blend_position_context.jsonl``. Tests that build a runner WITHOUT a
# configured path (e.g. tests/unit/rsi_v2/test_blend_runner_close_seam.py's
# _build_runner) therefore fall through to the repo file — which is
# gitignored, persists across runs, and accumulates stale position records.
# Observed failure shapes (all order/run-history dependent):
#   * close classification flips (exit_reason 'broker' instead of 'manual')
#     when a stale record for the same position id is found in the store;
#   * the conftest data-guard flags 'modified: data/blend_position_context.jsonl'
#     at teardown of the very tests the stale store corrupts.
# Fixture-level fix, mirroring the ``_pin_trading_db_path`` pattern: point the
# env var at each test's tmp_path in setup and at a session scratch path in
# teardown, so the live environment NEVER carries the repo default between
# or after tests (background threads can outlive a test). Instances resolve
# the path at __init__ time, so per-test env pinning covers every runner
# constructed inside the test. Tests that pass an explicit config path are
# unaffected (their config wins).
_SESSION_BLEND_CTX_SCRATCH = os.path.join(
    _SESSION_SCRATCH_DIR, "blend_position_context.jsonl"
)
os.environ["BLEND_POSITION_CONTEXT_PATH"] = os.environ.get(
    "BLEND_POSITION_CONTEXT_PATH"
) or _SESSION_BLEND_CTX_SCRATCH


@pytest.fixture(autouse=True)
def _pin_blend_position_context_path(tmp_path):
    """Card c921e1d8: no unit test may read or write the repo
    data/blend_position_context.jsonl store.

    Set the env var to this test's tmp_path AND keep the session default on
    the conftest-import-time session scratch (never the repo path), so stale
    records from earlier runs/tests can never re-classify a close or trip
    the data-guard teardown. Deliberately NOT monkeypatch-based: teardown
    must leave the SESSION scratch in place (like ``_pin_trading_db_path``),
    not restore the repo default.
    """
    ctx_path = tmp_path / "blend_position_context.jsonl"
    old_env = os.environ.get("BLEND_POSITION_CONTEXT_PATH")
    os.environ["BLEND_POSITION_CONTEXT_PATH"] = str(ctx_path)
    try:
        yield
    finally:
        os.environ["BLEND_POSITION_CONTEXT_PATH"] = _SESSION_BLEND_CTX_SCRATCH


# ---------------------------------------------------------------------------
# External writer exemption (card 22fb282b, followup4)
# ---------------------------------------------------------------------------
# The live forward-test engine (scripts/launch_blend_forward_test.py) writes
# FIVE repo data/ files from a SEPARATE PROCESS outside any pytest run:
#
#   1. data/heartbeat_trading.json          (~5s heartbeat)
#   2. data/edge_telemetry_state.json       (telemetry state)
#   3. data/forex/equity_snapshots.jsonl    (equity snapshots, basename match)
#   4. data/forward_test_health.json        (health probe)
#   5. data/overseer_state.json             (overseer state)
#
# When the engine is running, the snapshot-vs-current diff in
# ``_guard_repo_data_writes`` would otherwise flag every one of these
# externally-written files as test pollution, producing intermittent
# teardown ERROR across the entire test suite (the per-file whack-a-mole
# is over — this is a conftest-level defect). The five basenames are
# basenames (not full paths) so coverage is automatic for ``forex/``.
#
# The exemption is CONDITIONAL on the engine actually running: if the
# engine is down (e.g. CI, dev box, post-shutdown), these files revert
# to strict guard behaviour so a genuine test write to one of them will
# still fail. Engine detection uses /proc scanning (Linux-native,
# deterministic, no subprocess flakiness) for the signatures in
# ``_ENGINE_CMDLINE_SIGNATURES`` (card 3bc7ff40: the original launcher
# script and the ``run_wave5_paper_demo`` module running in prod as pid
# 34400; the module was renamed to ``run_paper_engine`` by card 1ab53324).
_EXTERNAL_WRITER_FILES: frozenset[str] = frozenset({
    "heartbeat_trading.json",
    "edge_telemetry_state.json",
    "equity_snapshots.jsonl",
    "forward_test_health.json",
    "overseer_state.json",
    # Live DuckDB market store + its write-ahead log (card 46d7cfed,
    # 2026-11-27): the ayumi-engine writer holds data/ayumi_market.duckdb
    # open and its .wal mutates asynchronously during pytest runs in the
    # MAIN checkout, so the teardown diff intermittently attributed the
    # live service's WAL writes to whichever test happened to run (false
    # positive; verified via lsof: the live process holds the file).
    # Basename match keeps this correct for any data/ layout.
    "ayumi_market.duckdb",
    "ayumi_market.duckdb.wal",
    # Single-writer flock sidecar (card ce0ca25f, 2026-11-28): the live
    # ayumi-cb3-collector holds data/ayumi_market.lock; its mtime can be
    # touched by lock churn in the collector's cycle window. Same basename
    # reasoning as the store/WAL entries above.
    "ayumi_market.lock",
})

# External writer for ``data/ci-watch/`` (card 14fea817 rework round 1,
# 2026-12-06): the systemd user unit ``ayumi-ci-watcher.service`` runs
# ``/usr/bin/python3 <engine-root>/scripts/ci/run_watcher.py`` on a ~5-minute
# timer against the MAIN checkout, appending to ``data/ci-watch/last-run``,
# ``watcher.log``, ``red-queue.jsonl`` and ``merge-queue.jsonl``. The teardown
# diff intermittently attributed those live writes to whichever test happened
# to be in flight (observed: 3 teardown errors on the post-merge retest batch
# — test_blend_optimizer TestOptimizerIntegration x2 and sweep_runner
# test_all_grid_points_produce_results — reproduced on main timed to the
# watcher fire and in a clean worktree with a writer simulator). This is the
# same false-positive class as the DuckDB WAL entry above; it is NOT a test
# write: no code path in the affected test files touches ci-watch (grep is
# zero across the card's allowed files).
#
# The exemption is scoped to the ``data/ci-watch/`` subdirectory (NOT
# basename-wide: ``last-run``/``watcher.log`` are too generic to exempt by
# basename anywhere under data/) and is CONDITIONAL on the writer process
# actually running, so with the watcher down a genuine test write to
# ci-watch still fails the guard (fail-closed, same contract as the engine
# exemption).
_CI_WATCH_DIR_NAME = "ci-watch"
_CI_WATCH_WRITER_SIGNATURES: tuple[str, ...] = ("run_watcher",)

# Process-commandline substrings that identify a live external writer for
# the files above (card 3bc7ff40). The engine historically launched as
# ``scripts/launch_blend_forward_test.py``; production has run
# ``python -m run_wave5_paper_demo`` (pre-rename, pid 34400) and now
# ``python -m run_paper_engine`` (post-rename, card 1ab53324). Detection
# accepts ANY of these substrings so all launch paths are recognized; no
# other process name engages the exemption.
#   * ``scripts/cb3_collector.py`` (card ce0ca25f, 2026-11-28): the LIVE
#   CB3 backfill collector daemon runs as
#   ``.venv/bin/python3 scripts/cb3_collector.py --db data/ayumi_market.duckdb``
#   on the canonical root and mutates the same DuckDB store/WAL (plus the
#   gap ledger, which lives INSIDE the store as a table — no separate
#   file) on its ~300s cycle. Its T0-observed teardown race is exactly
#   the card 46d7cfed class: the teardown diff attributed the live
#   daemon's WAL writes to whichever test happened to run (evidence:
#   card 455dac59 close-out, 2026-11-26 14:46Z).
_ENGINE_CMDLINE_SIGNATURES: tuple[str, ...] = (
    "launch_blend_forward_test",
    "run_wave5_paper_demo",
    "run_paper_engine",
    "cb3_collector",
)


def _any_process_matches(signatures: tuple[str, ...]) -> bool:
    """Return True iff any live process cmdline contains a signature.

    Implementation: scan ``/proc/<pid>/cmdline`` for any process whose
    command line contains one of ``signatures``. /proc is Linux-only;
    the external writers it detects are Linux-only (they rely on Linux
    process control and POSIX signals), so the platform assumption is
    consistent. This avoids subprocess flakiness (PATH issues, pgrep
    exit-code variability, race between check and fixture yield).
    """
    proc_dir = Path("/proc")
    if not proc_dir.is_dir():
        return False
    for pid_dir in proc_dir.iterdir():
        if not pid_dir.name.isdigit():
            continue
        try:
            cmdline_bytes = (pid_dir / "cmdline").read_bytes()
        except (OSError, PermissionError):
            continue
        cmdline = cmdline_bytes.replace(b"\x00", b" ").decode("utf-8", errors="ignore")
        if any(sig in cmdline for sig in signatures):
            return True
    return False


def _is_engine_running() -> bool:
    """Return True iff a known engine process is running on this host.

    Scans ``/proc`` for ``_ENGINE_CMDLINE_SIGNATURES`` via
    ``_any_process_matches``. The engine historically launched as
    ``scripts/launch_blend_forward_test.py``; production has run
    ``python -m run_wave5_paper_demo`` (pre-rename, pid 34400) and now
    ``python -m run_paper_engine`` (post-rename, card 1ab53324).
    """
    return _any_process_matches(_ENGINE_CMDLINE_SIGNATURES)


def _is_ci_watch_writer_running() -> bool:
    """Return True iff the live ci-watch merge watcher is running.

    Matches ``run_watcher`` in any process cmdline (the
    ``ayumi-ci-watcher.service`` ExecStart and any in-flight run of
    ``scripts/ci/run_watcher.py``). No other process name engages the
    ci-watch exemption.
    """
    return _any_process_matches(_CI_WATCH_WRITER_SIGNATURES)


@pytest.fixture(autouse=True)
def _guard_repo_data_writes():
    """Fail any test that writes under ``<repo>/data/``.

    Snapshots ``(mtime_ns, size, inode)`` for every file under
    ``<repo>/data/`` before yielding, then re-scans after the test body
    returns. Any modified, created, or deleted file is reported as a hard
    test failure with ``pytest.fail``.

    The fixture is a pure observer: it does not patch or redirect any
    code path, so it works alongside the per-test ``tmp_path`` fixtures
    that isolate signal-stats and risk-guard writes. Tests that already
    use ``tmp_path`` (or any non-``data/`` location) are unaffected.

    External-writer exemption (card 22fb282b, followup4): when the live
    forward-test engine ``launch_blend_forward_test`` is running, the
    five externally-written files listed in ``_EXTERNAL_WRITER_FILES``
    are exempted from the snapshot/comparison (matched by basename).
    When the engine is NOT running, those files revert to strict guard
    behaviour so any genuine test pollution to them still fails. This
    is the structural fix that supersedes per-file whack-a-mole module
    shadow fixtures (e.g. tests/integration/test_ctrader_risk_guard.py's
    prior ``_guard_repo_data_writes`` override is removed in followup4;
    the companion ``_isolate_risk_guard_and_dependencies`` path-isolation
    fixture is kept as genuine defense-in-depth).

    Performance: ``data_dir.rglob('*')`` is O(N) on the file count; with
    a few hundred state files this adds <5ms per test, which is well
    within the per-test overhead budget. The fixture short-circuits when
    ``<repo>/data/`` does not exist.
    """
    data_dir = _REPO_ROOT / "data"
    if not data_dir.is_dir():
        yield
        return

    engine_running = _is_engine_running()
    excluded_names = _EXTERNAL_WRITER_FILES if engine_running else frozenset()
    ci_watch_writer_running = _is_ci_watch_writer_running()

    def _is_exempt(path: Path) -> bool:
        # Basename exemption: live-engine externally-written files (above).
        if path.name in excluded_names:
            return True
        # Directory-scoped exemption: live ci-watch watcher output. Only
        # files directly inside data/ci-watch/ are exempted, and only while
        # the watcher process is live (fail-closed when it is down).
        if ci_watch_writer_running:
            try:
                rel = path.relative_to(data_dir)
            except ValueError:
                return False
            if len(rel.parts) == 2 and rel.parts[0] == _CI_WATCH_DIR_NAME:
                return True
        return False

    lock_fh = _data_guard_flock(fcntl.LOCK_EX)
    try:
        snapshot: dict[str, tuple[int, int, int]] = {}
        for path in data_dir.rglob("*"):
            if path.is_file() and not _is_exempt(path):
                st = path.stat()
                snapshot[str(path.resolve())] = (st.st_mtime_ns, st.st_size, st.st_ino)
    finally:
        _data_guard_unlock(lock_fh)

    yield

    lock_fh = _data_guard_flock(fcntl.LOCK_EX)
    try:
        violations: list[str] = []
        current_files: set[str] = set()
        if data_dir.is_dir():
            for path in data_dir.rglob("*"):
                if path.is_file() and not _is_exempt(path):
                    key = str(path.resolve())
                    current_files.add(key)
                    if key in snapshot:
                        pre_mtime, pre_size, pre_ino = snapshot[key]
                        st = path.stat()
                        if (
                            st.st_mtime_ns != pre_mtime
                            or st.st_size != pre_size
                            or st.st_ino != pre_ino
                        ):
                            try:
                                rel = path.relative_to(_REPO_ROOT)
                            except ValueError:
                                rel = path
                            violations.append(f"modified: {rel}")
                    else:
                        try:
                            rel = path.relative_to(_REPO_ROOT)
                        except ValueError:
                            rel = path
                        violations.append(f"created: {rel}")

        deleted = set(snapshot.keys()) - current_files
        for key in sorted(deleted):
            try:
                rel = Path(key).relative_to(_REPO_ROOT)
            except ValueError:
                rel = Path(key)
            violations.append(f"deleted: {rel}")
    finally:
        _data_guard_unlock(lock_fh)

    if violations:
        pytest.fail(
            "Test wrote under <repo>/data/ — use tmp_path-based fixtures "
            "instead. Violations: " + "; ".join(violations[:5])
        )


# Autouse: ensure RiskGuard default state file doesn't leak between tests.
@pytest.fixture(autouse=True)
def _isolate_risk_guard_state(monkeypatch, tmp_path):
    """Redirect RiskGuard's default state_path to a temp dir so tests
    don't pick up production state or pollute each other.

    Two layers: (a) patch ``RiskGuard.__init__.__defaults__`` so direct
    ``RiskGuard()`` calls without args resolve to the tmp_path, and
    (b) wrap ``RiskGuard.__init__`` so any caller that explicitly passes
    the production literal path ``data/state/risk_guard_state.json``
    (e.g. PaperTrader, which always passes ``state_path=state_path or
    "data/state/risk_guard_state.json"``) is redirected to the tmp_path.
    """
    from adapters.ctrader.risk_guard import RiskGuard as _RG

    fake_state = str(tmp_path / "risk_guard_state.json")
    monkeypatch.setattr(
        "adapters.ctrader.risk_guard.RiskGuard.__init__.__defaults__",
        (None, 100000.0, fake_state),
    )

    _PROD_RG_PATH = "data/state/risk_guard_state.json"

    original_init = _RG.__init__

    def _init_wrapper(self, *args, **kwargs):
        # If state_path was not provided as kwarg AND positional args
        # don't carry an explicit state_path (3rd positional), don't
        # touch anything — defaults already patched.
        # If state_path was provided AND it equals the production
        # literal, swap to tmp_path.
        if "state_path" in kwargs and kwargs["state_path"] == _PROD_RG_PATH:
            kwargs["state_path"] = fake_state
        return original_init(self, *args, **kwargs)

    monkeypatch.setattr(_RG, "__init__", _init_wrapper)
    yield


@pytest.fixture(autouse=True)
def _isolate_signal_stats(monkeypatch, tmp_path):
    """Redirect SignalStatsRecorder's default log path to a temp dir so
    tests don't pollute the production signal_stats.jsonl file."""
    fake_log = str(tmp_path / "signal_stats.jsonl")
    # Patch the SignalStatsRecorder default path
    _patch_optional_target(
        monkeypatch,
        "signal_engine.signal_stats.SignalStatsRecorder.__init__.__defaults__",
        (fake_log,),
    )
    # Also patch PaperTrader's default stats_log_path
    _patch_optional_target(
        monkeypatch,
        "adapters.ctrader.paper_trader.PaperTrader.__init__.__defaults__",
        # 2026-12-04 (CI closeout, cards c4c2fbd0/7a3cc001 lane): card
        # d3bf8456 added kill_switch_enforce + kill_switch_state_dir to
        # PaperTrader.__init__, growing positional defaults from 6 to 8.
        # pytest right-aligns a short __defaults__ tuple, which shifted
        # state_path onto the 100000.0 balance literal (Path(100000.0)
        # TypeError in RiskGuard._restore_state) and made ftmo_config/
        # position_config required (PaperTrader() TypeError). The tuple
        # below is the full 8-default signature; fake_log stays aligned
        # with stats_log_path (param index 5).
        (None, None, 100000.0, None, None, fake_log, None, None),
    )
    yield


@pytest.fixture(autouse=True)
def _isolate_edge_telemetry(monkeypatch, tmp_path):
    """Redirect EdgeTelemetryTracker's default persist path to a temp
    dir so tests don't pollute the production data/edge_telemetry.jsonl
    file. Pair with cluster A teardown-isolation guard.
    """
    fake_path = str(tmp_path / "edge_telemetry.jsonl")
    _patch_optional_target(
        monkeypatch,
        "risk.edge_telemetry.EdgeTelemetryTracker.__init__.__defaults__",
        (fake_path,),
    )
    yield


def _patch_optional_target(monkeypatch, target, value) -> bool:
    """String-target ``monkeypatch.setattr`` that tolerates a missing
    OPTIONAL dependency.

    Importing the target module can transitively pull in heavy optional
    dependencies (e.g. pandas via ``forex_bot.signal_engine.backtest_bridge``)
    that are not installed on HOST test lanes. In that case the isolation
    target does not exist and patching is impossible; skipping the isolation
    for that test is correct — turning a missing optional dependency into a
    session-wide collection/setup error is not.

    Fail closed on anything that is NOT the missing-optional-dependency
    shape: string-target imports raise ``ModuleNotFoundError`` directly, or
    ``ImportError`` ("import error in <module>: ...") whose ``__cause__`` is
    a ``ModuleNotFoundError``. Any other error propagates.

    Returns True if the patch was applied.
    """
    # Allowlist of known-optional missing modules (MEDIUM-1, card 8562abde).
    # Each entry must be a PROVEN optional third-party dep on the host lane:
    # - "pandas": docker-only heavy dep; host test lanes are pandas-free and
    #   config/adapters import it defensively.
    # - "ctrader_open_api": card dd6018e8 — CVE-remediated vendor artifact;
    #   host lanes legitimately run without it (pre-install or slim lanes),
    #   and adapters/ctrader modules import it defensively.
    _OPTIONAL_MISSING_MODULES: frozenset[str] = frozenset({"pandas", "ctrader_open_api"})

    try:
        monkeypatch.setattr(target, value)
    except ModuleNotFoundError as exc:
        if (exc.name or "").rsplit(".", 1)[-1] not in _OPTIONAL_MISSING_MODULES:
            raise
        return False
    except ImportError as exc:
        # ImportError ("import error in <module>: ...") wrapping a
        # ModuleNotFoundError as __cause__ is the same missing-optional
        # shape; apply the same allowlist. Anything else fails closed.
        cause = exc.__cause__
        if not isinstance(cause, ModuleNotFoundError):
            raise
        if (cause.name or "").rsplit(".", 1)[-1] not in _OPTIONAL_MISSING_MODULES:
            raise
        return False
    return True


def _ctrader_open_api_available() -> bool:
    """True iff the (remediated) ``ctrader_open_api`` package is importable.

    Card dd6018e8 ctrader import guard. Uses ``find_spec`` (never an import)
    so the probe itself cannot pull the package or its heavy transitive
    deps into the test process.
    """
    import importlib.util

    try:
        return importlib.util.find_spec("ctrader_open_api") is not None
    except (ImportError, ValueError):
        # A broken import surface must not crash the probe; absence is the
        # only fact this helper reports.
        return False


@pytest.fixture(autouse=True)
def _isolate_heartbeat(monkeypatch, tmp_path):
    """Redirect ForwardTestEngine's ``_HEARTBEAT_FILE`` module constant
    so tests don't pollute the production data/heartbeat_trading.json
    file. Pair with cluster A teardown-isolation guard.

    Card dd6018e8 ctrader import guard: when ``ctrader_open_api`` is not
    installed, ``adapters.ctrader.forward_test_engine`` cannot be imported
    at all (module-level ctrader_open_api imports), so no heartbeat writer
    from this process exists to redirect. Skip the patch instead of letting
    the string-target import fail inside this autouse fixture — that
    failure used to error EVERY test on the host lane and break standard
    pytest entry (tests/conftest.py:300 ImportError pre-fix). With the
    remediated artifact installed, the patch applies exactly as before.
    """
    if not _ctrader_open_api_available():
        yield
        return
    fake_path = str(tmp_path / "heartbeat_trading.json")
    _patch_optional_target(
        monkeypatch,
        "adapters.ctrader.forward_test_engine._HEARTBEAT_FILE",
        fake_path,
    )
    yield


# ---------------------------------------------------------------------------
# Backtest stub isolation
# ---------------------------------------------------------------------------
# Some unit tests (e.g. ``test_forward_test_flag_persistence.py``) install fake
# ``backtest.*`` stubs at import time to avoid heavy transitive dependencies.
# If those stubs leak into other test modules during collection, imports of
# real backtest symbols fail and the full suite breaks.
#
# The hook runs before pytest imports each test module, and the autouse fixture
# runs around every test, so stub-dependent tests get their stubs restored and
# real-backtest tests get a clean import environment.


def _remove_backtest_stubs():
    """Pop all ``backtest.*`` stub modules from ``sys.modules``.

    Returns a dict of the popped modules so they can be restored later. A
    module is treated as a stub if it (or its parent ``backtest`` package)
    carries the marker ``_tsukasa_stub = True``.
    """
    saved = {}
    bt_pkg = sys.modules.get("backtest")
    pkg_is_stub = bt_pkg is not None and getattr(bt_pkg, "_tsukasa_stub", False)

    for key in list(sys.modules.keys()):
        if key.startswith("backtest"):
            mod = sys.modules.get(key)
            if mod is None:
                continue
            if getattr(mod, "_tsukasa_stub", False) or pkg_is_stub:
                saved[key] = sys.modules.pop(key)
    return saved


# Collection-time isolation: run before each test module is collected so every
# module imports the real backtest package.
def pytest_pycollect_makemodule(module_path, parent):
    _remove_backtest_stubs()


# Per-test isolation: run before/after every test so stub-dependent tests have
# their stubs restored and real-backtest tests get a clean import environment.
@pytest.fixture(autouse=True)
def _isolate_backtest_stub():
    saved = _remove_backtest_stubs()
    yield
    for key, mod in saved.items():
        if key not in sys.modules:
            sys.modules[key] = mod


@pytest.fixture
def tmp_state_dir(tmp_path):
    d = tmp_path / "kill_switches"
    d.mkdir()
    return str(d)


@pytest.fixture
def mock_kill_switch(tmp_state_dir):
    from adapters.ctrader.kill_switch import KillSwitchManager

    mgr = KillSwitchManager(state_dir=tmp_state_dir)
    return mgr


# Card c4c2fbd0 safety net: after the session, name any still-alive broker
# worker threads (broker-reconcile / broker-order-submit / broker-order-events)
# and dump their stacks instead of letting parked daemons hang or wedge the
# run silently. No-op for runs that never started broker threads (a plain
# threading.enumerate scan; no import-time side effects, no ordering).
def pytest_sessionfinish(session, exitstatus):
    alive = [
        t for t in threading.enumerate()
        if t.name.startswith("broker-") and t.is_alive()
    ]
    if not alive:
        return
    import faulthandler

    print(
        f"\nWARNING: {len(alive)} broker thread(s) still alive at session "
        "finish (parked daemon leak — card c4c2fbd0 signature): "
        + ", ".join(sorted(t.name for t in alive)),
        flush=True,
    )
    faulthandler.dump_traceback()


# Card a30e15de: shared broker-feed registry + bounded close teardown.
# Hoisted from tests/unit/adapters/ctrader/test_broker_feed_reader_dispatch.py
# (card c4c2fbd0) so every feed-building test inherits the same bounded
# teardown. Feeds created by ANY test register themselves via
# ``track_broker_feed(feed)``; the autouse fixture below closes them even
# when an assertion fails mid-test (un-stopped feeds leak the
# broker-reconcile thread parked on _reconcile_stop.wait at
# broker_feed_adapter.py:1498 plus idle broker-order-submit executor
# workers). Weakrefs so already-closed feeds drop out naturally.
_LIVE_FEEDS: list[weakref.ReferenceType] = []


def track_broker_feed(feed) -> None:
    """Register a live BrokerSpotFeed for the autouse bounded teardown."""
    _LIVE_FEEDS.append(weakref.ref(feed))


@pytest.fixture(autouse=True)
def _bounded_broker_feed_teardown():
    """Card a30e15de: close every registered feed this test created,
    even when the test fails before its inline feed.stop()/close().

    close() is bounded by construction (reconcile join timeout=3s,
    executor shutdown with cancel_futures), so this teardown can never
    reproduce the original unbounded hang. If a reconcile thread is
    STILL alive after close, dump all thread stacks and fail loudly
    instead of leaving a parked daemon behind for the next test.
    """
    yield
    while _LIVE_FEEDS:
        ref = _LIVE_FEEDS.pop()
        feed = ref()
        if feed is None:
            continue
        feed.close()
        thread = feed._reconcile_thread
        if thread is not None and thread.is_alive():
            import faulthandler
            import sys

            faulthandler.dump_traceback(file=sys.stderr)
            raise AssertionError(
                f"broker-reconcile thread {thread.name!r} still alive after "
                "bounded feed.close() — leaked sweep thread would park the "
                "suite on _reconcile_stop.wait (broker_feed_adapter.py:1498)"
            )
