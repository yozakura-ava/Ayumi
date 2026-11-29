"""GATE-1 acceptance checks (spec §9): exact numbers, holdout disjointness,
best-of-N stricter bar, and the null-metric BLOCK — plus the hostile fixtures
§8/§9 require (null drawdown, empty ledger, alive-but-zero stats).
"""

from __future__ import annotations

import ast
import pathlib
from dataclasses import replace
from datetime import datetime, timezone

import pytest
from cabal_gate.evidence import (
    HoldoutViolation,
    assert_holdout_disjoint,
    compile_evidence,
    compute_fp_adjusted_win_rate,
    compute_max_drawdown,
)
from cabal_gate.types import (
    BarStatus,
    BlockReason,
    EvidenceWindow,
    MetricStatus,
    Outcome,
    SignalRef,
    SignalStats,
)

from tests.unit.cabal_gate.conftest import LEDGER_TRADES, make_bar, make_trade

UTC = timezone.utc


# ---------------------------------------------------------------------------
# Fixture ledger -> exact evidence numbers
# ---------------------------------------------------------------------------


def test_trade_count_is_exact(ledger_trades, holdout_window, good_stats, signal):
    evidence = compile_evidence(signal, ledger_trades, good_stats, holdout_window)
    assert evidence.trade_count.value == 10
    assert evidence.trade_count.status is MetricStatus.OK


def test_fp_adjusted_win_rate_is_exact(ledger_trades, holdout_window, good_stats, signal):
    """7 wins / 10 qualified trades = 0.70 raw, minus the 0.10 fp baseline."""
    evidence = compile_evidence(signal, ledger_trades, good_stats, holdout_window)
    assert evidence.win_rate.value == pytest.approx(0.60)
    assert evidence.win_rate.status is MetricStatus.OK


def test_win_rate_only_counts_trades_at_the_confidence_threshold(
    holdout_window, good_stats, signal
):
    """A high-confidence trade must not dilute the qualified sample."""
    mixed = [
        make_trade(is_win=True, net_pnl=10.0, day=1, confidence=0.90),
        make_trade(is_win=True, net_pnl=10.0, day=2, confidence=0.90),
        make_trade(is_win=False, net_pnl=-10.0, day=3, confidence=0.10),
    ]
    evidence = compile_evidence(signal, mixed, good_stats, holdout_window)
    # 2 qualified wins out of 2 -> 1.00 raw, minus 0.10 baseline.
    assert evidence.win_rate.value == pytest.approx(0.90)


def test_max_drawdown_is_exact(ledger_trades, holdout_window, good_stats, signal):
    """Equity peaks at 550 overall; worst peak-to-trough is 270 -> 210 = 60."""
    evidence = compile_evidence(signal, ledger_trades, good_stats, holdout_window)
    assert evidence.max_drawdown.value == pytest.approx(60 / 550)
    assert evidence.max_drawdown.status is MetricStatus.OK


def test_a_never_losing_series_is_a_genuine_zero_drawdown(signal):
    """0.0 here is a real measurement, and must survive as OK — not EMPTY_WINDOW."""
    winners = [make_trade(is_win=True, net_pnl=50.0, day=d) for d in range(1, 5)]
    window = EvidenceWindow(
        label="w", start=datetime(2026, 10, 1, tzinfo=UTC), end=datetime(2026, 11, 1, tzinfo=UTC)
    )
    stats = SignalStats(signal, 0.10, 0.70, 0.75, 0.0, 10.0, True)
    evidence = compile_evidence(signal, winners, stats, window)
    assert evidence.max_drawdown.value == 0.0
    assert evidence.max_drawdown.status is MetricStatus.OK


# ---------------------------------------------------------------------------
# Holdout disjointness
# ---------------------------------------------------------------------------


def test_holdout_disjoint_windows_pass(holdout_window, derived_window):
    assert not holdout_window.overlaps(derived_window)
    assert_holdout_disjoint(holdout_window, derived_window)  # does not raise


def test_overlapping_evaluation_window_raises(overlapping_window, derived_window):
    assert overlapping_window.overlaps(derived_window)
    with pytest.raises(HoldoutViolation) as exc:
        assert_holdout_disjoint(overlapping_window, derived_window)
    assert "overlaps" in str(exc.value)


def test_a_derived_window_is_not_disjoint_from_itself(derived_window):
    with pytest.raises(HoldoutViolation):
        assert_holdout_disjoint(derived_window, derived_window)


def test_adjacent_windows_are_disjoint(holdout_window, derived_window):
    """W ending exactly when W+1 begins is the specified boundary case."""
    assert derived_window.end == holdout_window.start
    assert not derived_window.overlaps(holdout_window)


# ---------------------------------------------------------------------------
# Best-of-N stricter bar
# ---------------------------------------------------------------------------


def test_required_win_rate_is_monotone_in_n(holdout_window):
    bar = make_bar(min_win_rate=0.45)
    assert bar.required_win_rate(1) == pytest.approx(0.45)
    n2 = bar.required_win_rate(2)
    n5 = bar.required_win_rate(5)
    n20 = bar.required_win_rate(20)
    assert n2 > 0.45
    assert n5 > n2
    assert n20 > n5


def test_a_best_of_n_selection_is_blocked_when_only_the_unadjusted_bar_would_pass(
    holdout_window, ledger_trades, good_stats, signal, derived_window, bound_temporal
):
    """Win rate 0.50 clears a 0.45 bar outright but not the best-of-10 bar."""
    from cabal_gate.bar import evaluate_evidence_against_bar

    bar = make_bar(min_win_rate=0.45, derived_window=derived_window, temporal=bound_temporal)
    active = replace(bar, status=BarStatus.ACTIVE, ratified_by="owner", ratified_at=datetime(2026, 10, 2, tzinfo=UTC))

    solo = compile_evidence(signal, ledger_trades, good_stats, holdout_window, candidates_considered=1)
    best_of_ten = compile_evidence(
        signal, ledger_trades, good_stats, holdout_window, candidates_considered=10
    )

    now = datetime(2026, 10, 19, 12, 0, tzinfo=UTC)
    solo_decision = evaluate_evidence_against_bar(solo, active, now=now)
    n_decision = evaluate_evidence_against_bar(best_of_ten, active, now=now)

    assert solo_decision.outcome is Outcome.PASS
    assert n_decision.outcome is Outcome.BLOCK
    assert n_decision.reason is BlockReason.BELOW_BAR
    assert "best-of-10" in n_decision.detail


# ---------------------------------------------------------------------------
# Hostile fixtures — each must yield evidence-incomplete, not a number
# ---------------------------------------------------------------------------


def test_null_drawdown_blocks_instead_of_reporting_zero(holdout_window, signal):
    """§8 alive-but-useless stats: a non-finite PnL is UNCOMPUTABLE, not 0.0."""
    trades = [make_trade(is_win=True, net_pnl=10.0, day=1)]
    trades[0] = replace(trades[0], net_pnl=float("nan"))
    stats = SignalStats(signal, 0.10, 0.70, 0.5, None, 10.0, True)

    metric = compute_max_drawdown(trades)
    assert metric.status is MetricStatus.UNCOMPUTABLE
    assert metric.value is None

    evidence = compile_evidence(signal, trades, stats, holdout_window)
    assert not evidence.is_complete


def test_empty_ledger_blocks(holdout_window, good_stats, signal):
    evidence = compile_evidence(signal, [], good_stats, holdout_window)
    assert not evidence.is_complete
    assert {m.status for m in evidence.metrics} == {MetricStatus.EMPTY_WINDOW}
    assert evidence.trade_count.value is None


def test_alive_but_zero_stats_block(holdout_window, ledger_trades, signal):
    """Heartbeat is fresh, but the published numbers are all null."""
    stats = SignalStats(
        signal=signal,
        fp_baseline=None,
        confidence_threshold=None,
        calibrated_win_rate=None,
        max_drawdown=None,
        heartbeat_age_seconds=12.0,
        heartbeat_source_present=True,
    )
    evidence = compile_evidence(signal, ledger_trades, stats, holdout_window)

    assert not evidence.is_complete
    assert evidence.trade_count.value == 10  # the ledger itself was read fine
    assert evidence.win_rate.status is MetricStatus.UNCOMPUTABLE
    assert evidence.max_drawdown.value is not None  # derivable from the ledger


def test_absent_stats_block(holdout_window, ledger_trades, signal):
    evidence = compile_evidence(signal, ledger_trades, None, holdout_window)
    assert not evidence.is_complete
    assert evidence.win_rate.status is MetricStatus.ABSENT


def test_heartbeat_source_absent_blocks(holdout_window, ledger_trades, signal):
    stats = SignalStats(signal, 0.10, 0.70, 0.5, 0.1, None, False)
    evidence = compile_evidence(signal, ledger_trades, stats, holdout_window)
    assert not evidence.is_complete
    assert evidence.win_rate.status is MetricStatus.ABSENT


def test_zero_dimensional_window_blocks(ledger_trades, good_stats, signal):
    """A window with no duration is empty by definition."""
    empty_window = EvidenceWindow(
        label="degenerate",
        start=datetime(2026, 10, 1, tzinfo=UTC),
        end=datetime(2026, 10, 1, tzinfo=UTC),
    )
    evidence = compile_evidence(signal, ledger_trades, good_stats, empty_window)
    assert not evidence.is_complete
    assert evidence.trade_count.status is MetricStatus.EMPTY_WINDOW


def test_trades_outside_the_window_are_not_counted(holdout_window, good_stats, signal):
    """Sept trades belong to W (derivation), not W+1 (holdout)."""
    september = [
        make_trade(
            is_win=True,
            net_pnl=999.0,
            day=1,
            window_start=datetime(2026, 9, 2, tzinfo=UTC),
        )
    ]
    evidence = compile_evidence(signal, september, good_stats, holdout_window)
    assert not evidence.is_complete
    assert evidence.trade_count.status is MetricStatus.EMPTY_WINDOW


def test_genuine_zero_and_incomplete_are_distinguishable(holdout_window, signal):
    """The §8 distinction, asserted directly on the Metric values."""
    winners = [make_trade(is_win=True, net_pnl=50.0, day=d) for d in range(1, 4)]
    stats = SignalStats(signal, 0.0, 0.70, 1.0, 0.0, 5.0, True)
    genuine = compile_evidence(signal, winners, stats, holdout_window)
    assert genuine.max_drawdown.value == 0.0
    assert genuine.max_drawdown.status is MetricStatus.OK

    incomplete = compile_evidence(signal, [], stats, holdout_window)
    assert incomplete.max_drawdown.value is None
    assert incomplete.max_drawdown.status is MetricStatus.EMPTY_WINDOW
    assert genuine.max_drawdown.value != incomplete.max_drawdown.value


def test_fp_adjusted_win_rate_can_go_negative_without_blocking(holdout_window, signal):
    """A negative adjusted rate is a real measurement — the bar decides, not the compiler."""
    trades = [make_trade(is_win=False, net_pnl=-10.0, day=d) for d in range(1, 4)]
    stats = SignalStats(signal, 0.10, 0.70, 0.0, 0.5, 5.0, True)
    metric = compute_fp_adjusted_win_rate(trades, stats)
    assert metric.status is MetricStatus.OK
    assert metric.value == pytest.approx(-0.10)


def test_compile_evidence_reads_only_the_trades_it_is_handed(signal):
    """Evidence is compiled per-signal; the caller scopes the ledger.

    The compiler filters by window, never by signal identity — a trade for a
    different (token, strategy, direction) that lands inside the window is still
    counted. That is deliberate: the caller owns signal scoping, and conflating
    the two here would hide a scoping bug rather than surface it.
    """
    other = SignalRef(token="ETH/USDT", strategy="cabal_breakout", direction="short")  # noqa: S106
    trades = [make_trade(is_win=True, net_pnl=10.0, day=1, sig=other)]
    window = EvidenceWindow(
        label="w", start=datetime(2026, 10, 1, tzinfo=UTC), end=datetime(2026, 11, 1, tzinfo=UTC)
    )
    evidence = compile_evidence(signal, trades, None, window)
    assert evidence.trade_count.value == 1
    assert evidence.signal == signal


def test_ledger_fixture_is_ten_trades():
    assert len(LEDGER_TRADES) == 10


# ---------------------------------------------------------------------------
# NFR-2 — read-only over evidence (the path-allowlist starts here)
# ---------------------------------------------------------------------------

#: The GATE-7 side-effect surface: audit record (GATE-6) + outbox (GATE-7).
#: ``audit.py`` arrived in S2; ``outbox.py`` arrived in S3 and was added here in
#: the SAME commit that added the module — which is the point: introducing a new
#: writing module breaks this test until someone names it as a GATE-7 surface,
#: rather than the allowlist being widened afterwards in a separate change that
#: no reviewer reads against the module it exempts.
ALLOWED_WRITE_MODULES = {"audit.py", "outbox.py"}

#: Filesystem mutators whose *spelling* is unambiguous — no non-filesystem API
#: in the standard library is called any of these. A violation regardless of
#: the receiver. ``write_text``/``write_bytes`` are here, not in the ambiguous
#: tier: they are the two most natural Python writes, they are what
#: ``audit.py`` itself uses, and their absence is exactly the blind spot the
#: round-1 review demonstrated by injecting them into a copy of the package.
FS_MUTATORS = frozenset(
    {
        "write_text",
        "write_bytes",
        "unlink",
        "rmdir",
        "mkdir",
        "makedirs",
        "touch",
        "symlink_to",
        "hardlink_to",
        "link_to",
        "rmtree",
        "rename",
        "mkstemp",
        "mkdtemp",
        "NamedTemporaryFile",
        "TemporaryFile",
        "open_code",
        "chmod",
        "chown",
        "fchmod",
        "fchown",
        "ftruncate",
        "utime",
        "copytree",
        "copyfile",
        "copy2",
    }
)

#: Filesystem mutators whose spelling is ALSO used by non-filesystem objects
#: (``str.replace``, ``list.remove``, ``handle.write``, ``shutil.move`` is not
#: ambiguous but ``obj.move()`` is, etc). This is the second tier of the
#: classifier, and it is the *whole* of the shipped discrimination: a call is
#: counted as a filesystem mutation whenever its name appears in either tier,
#: regardless of what the receiver is called. The one and only exemption is
#: import resolution — a call bound to a name proven (from this module's own
#: imports) to come from :data:`NON_FILESYSTEM_MODULES` is exempt, so
#: ``dataclasses.replace(x, y)`` and ``json.dumps(x)`` stay legal.
#:
#: There is deliberately no receiver-name heuristic here. The earlier revision
#: gated this tier on a "does the receiver *read like a path*" test, and the
#: review showed what that buys and costs: it was blind to ``p.write_text()``
#: where the receiver is simply ``p`` (and ``result().write_text(...)`` after an
#: assignment). Tier 1 already covers ``write_text``/``write_bytes`` outright, so
#: that blind spot does not exist — and a heuristic that fails toward the quiet
#: side is the wrong side to fail on in a guard. What this tier does accept is
#: the opposite cost: ``some_dict.pop()``-shaped false positives are possible,
#: and the self-tests below pin that the shipped package still scans clean.
FS_MUTATORS_ON_PATHS = frozenset(
    {"open", "write", "writelines", "replace", "remove", "copy", "move", "truncate"}
)

#: Modules whose import is itself the write capability.
FS_MODULES = {"shutil", "tempfile"}

#: Modules that are *known* not to provide filesystem mutations. A call bound
#: to one of these is exempt by import resolution — ``dataclasses.replace(x, y)``
#: and ``json.dumps(x)`` are language/serialisation features, not writes. This
#: is resolved from the imports rather than guessed from the spelling, so no
#: receiver-name convention is involved.
NON_FILESYSTEM_MODULES = {
    "collections",
    "copyreg",
    "dataclasses",
    "enum",
    "functools",
    "itertools",
    "json",
    "math",
    "re",
    "typing",
}


def _safe_bindings(tree: ast.Module) -> tuple[set[str], set[str]]:
    """``(bare names, module aliases)`` bound to non-filesystem imports."""
    bare: set[str] = set()
    aliases: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] in NON_FILESYSTEM_MODULES:
                    aliases.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if (node.module or "").split(".")[0] in NON_FILESYSTEM_MODULES:
                bare.update(alias.asname or alias.name for alias in node.names)
    return bare, aliases


def _gate_package() -> pathlib.Path:
    return pathlib.Path(__file__).resolve().parents[3] / "src" / "forex_bot" / "cabal_gate"


def _call_name(node: ast.Call) -> str | None:
    func = node.func
    return getattr(func, "id", None) or getattr(func, "attr", None)


def _receiver_text(node: ast.Call) -> str:
    """``self.path.parent``, ``os`` or (for a bare call) the callee name."""
    func = node.func
    if isinstance(func, ast.Attribute):
        return ast.unparse(func.value)
    return ast.unparse(func)


def _is_filesystem_call(
    node: ast.Call, safe_bare: set[str], safe_aliases: set[str]
) -> bool:
    """True when this call is a filesystem mutation.

    Deliberately asymmetric in the safe direction: anything spelled like a
    filesystem operation counts, unless the call is *provably* bound to a
    non-filesystem import. The previous revision tried to be clever with
    "does the receiver name look like a path?" and was blind to
    ``p.write_text()`` where the receiver is just ``p`` — a heuristic that
    fails toward the quiet side is the wrong side to fail on for a guard.
    """
    name = _call_name(node)
    if name is None:
        return False
    receiver = _receiver_text(node)
    if receiver in safe_bare or receiver in safe_aliases:
        return False
    return name in FS_MUTATORS or name in FS_MUTATORS_ON_PATHS


def scan_write_violations(package: pathlib.Path) -> list[str]:
    """Every NFR-2 write violation in ``package``. An empty list means compliant.

    This is the guard's single implementation. The acceptance test asserts it
    is empty for the real package; the self-tests below inject write calls into
    throwaway copies and assert it is *not* empty. A guard that cannot be shown
    to catch its own regression is not a guard — that was the round-1 finding,
    and it is why this scan is a function rather than inline asserts.
    """
    violations: list[str] = []
    for path in sorted(package.glob("*.py")):
        permitted = path.name in ALLOWED_WRITE_MODULES
        tree = ast.parse(path.read_text(), filename=str(path))
        safe_bare, safe_aliases = _safe_bindings(tree)
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                mod = getattr(node, "module", None) or ""
                names = [alias.name for alias in node.names]
                if mod.split(".")[0] in FS_MODULES or any(
                    name.split(".")[0] in FS_MODULES for name in names
                ):
                    violations.append(f"{path.name}:{node.lineno} imports a filesystem module")
                continue
            if permitted or not isinstance(node, ast.Call):
                continue
            if _is_filesystem_call(node, safe_bare, safe_aliases):
                violations.append(
                    f"{path.name}:{node.lineno} performs filesystem call "
                    f"{_call_name(node)}() on {_receiver_text(node)}"
                )
    return violations


#: The audit record's own write destinations. Every filesystem mutator in
#: ``audit.py`` must be called on one of these three — the store, its ops
#: backup, and the sync marker that proves the daily cadence ran. A destination
#: spelled anywhere else is a third write surface, which GATE-7 does not have.
AUDIT_WRITE_DESTINATIONS = ("self.path", "self.backup_path", "self.marker_path")

#: The outbox's write destinations. One: the store it was handed. GATE-7 says
#: "one outbox record", so a second destination here — an index, a lock file, a
#: backup copy — would be a second write surface wearing a plausible name.
OUTBOX_WRITE_DESTINATIONS = ("self.path",)


def _write_destination_aliases(tree: ast.Module, allowed: tuple[str, ...]) -> set[str]:
    """Local names bound directly to one of ``allowed``'s destinations.

    ``marker_path = self.marker_path`` is the same destination under another
    name; rejecting it would push the code into repeating the attribute access
    inline for no safety gain. Chained aliases resolve to a fixpoint.

    ``allowed`` is a parameter rather than a module constant because two
    surfaces now resolve this way: the audit record (three destinations) and
    the outbox (one). Sharing the resolver is the point — a second, subtly
    different copy is how the two assertions drift apart.
    """
    sources = set(allowed)
    aliases: set[str] = set()
    changed = True
    while changed:
        changed = False

        def _add(name: str) -> None:
            nonlocal changed
            if name not in aliases:
                aliases.add(name)
                changed = True

        # ``marker_path = self.marker_path`` — the same destination, another name.
        for node in ast.walk(tree):
            if not isinstance(node, ast.Assign):
                continue
            source = ast.unparse(node.value)
            if source in sources or source in aliases:
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        _add(target.id)

        # ``with self.path.open("a") as handle:`` — the handle wraps an allowed
        # destination, so ``handle.write(...)`` is a write to that destination.
        for node in ast.walk(tree):
            if not isinstance(node, (ast.With, ast.AsyncWith)):
                continue
            for item in node.items:
                if item.optional_vars is None or not isinstance(item.optional_vars, ast.Name):
                    continue
                opened = ast.unparse(item.context_expr)
                if any(opened.startswith(f"{dest}.") for dest in sources):
                    _add(item.optional_vars.id)
    return aliases


def audit_write_sites(source: str) -> list[tuple[int, str, str]]:
    """``(lineno, receiver, call)`` for every filesystem mutator in ``source``."""
    tree = ast.parse(source)
    safe_bare, safe_aliases = _safe_bindings(tree)
    sites: list[tuple[int, str, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _is_filesystem_call(node, safe_bare, safe_aliases):
            name = _call_name(node) or "?"
            sites.append((node.lineno, _receiver_text(node), name))
    return sites


def _copy_package(tmp_path: pathlib.Path) -> pathlib.Path:
    """A scratch copy of the package — injections never touch the real one."""
    package = _gate_package()
    destination = tmp_path / "cabal_gate"
    destination.mkdir()
    for module in sorted(package.glob("*.py")):
        (destination / module.name).write_text(module.read_text())
    return destination


def test_nfr2_writes_are_path_allowlisted_to_the_gate7_surfaces():
    """Static guard, NFR-2: writes are confined to the two GATE-7 surfaces.

    S2 added the GATE-6 audit store, which is (by spec) one of the only two
    places the gate may write. So the S1 blanket ban becomes a *path
    allowlist*: ``audit.py`` — the audit-record surface — may perform the
    filesystem calls a durable append-only record needs, and every other module
    in the package must still be provably incapable of writing anything at all.

    The allowlist is by module, not by eyeball: adding a second writing module
    fails this test until someone names it as a GATE-7 surface.
    """
    package = _gate_package()
    assert sorted(p.name for p in package.glob("*.py")), f"no gate modules found under {package}"
    assert scan_write_violations(package) == []


def test_nfr2_guard_detects_the_write_calls_it_was_proved_blind_to(tmp_path):
    """Rin's round-1 adversarial probe, verbatim, as a regression test.

    The review copied the package to a scratch dir, injected
    ``path.write_text`` + ``path.write_bytes`` into a non-allowlisted module,
    and got NOT DETECTED — so NFR-2 was not being enforced at all. That exact
    probe now has to fail loudly, or the regression is free to come back.
    """
    package = _copy_package(tmp_path)
    with (package / "evidence.py").open("a") as handle:
        handle.write(
            "\n\ndef sneaky(path):\n"
            '    path.write_text("PWNED")\n'
            '    return path.write_bytes(b"x")\n'
        )

    violations = scan_write_violations(package)
    assert any("write_text()" in v for v in violations), violations
    assert any("write_bytes()" in v for v in violations), violations


@pytest.mark.parametrize(
    "snippet",
    [
        'def probe(p):\n    p.write_text("x")\n',
        'def probe(p):\n    p.write_bytes(b"x")\n',
        "def probe(p):\n    p.touch()\n",
        "def probe(p):\n    p.mkdir(parents=True)\n",
        "def probe(p):\n    p.unlink()\n",
        "def probe(p):\n    p.rename(other)\n",
        "def probe(p):\n    p.replace(other)\n",
        "def probe(p):\n    return p.symlink_to(other)\n",
        "def probe(p):\n    return p.open('a')\n",
        "def probe(target):\n    with open(target, 'w') as handle:\n        handle.write('x')\n",
        "def probe(p):\n    import os\n\n    os.remove(p)\n",
        "def probe(src, dest):\n    import shutil\n\n    shutil.copy(src, dest)\n",
        "def probe():\n    import tempfile\n",
        "def probe(p):\n    p.truncate()\n",
        "def probe(p):\n    p.chmod(0o644)\n",
    ],
    ids=[
        "path-write-text",
        "path-write-bytes",
        "path-touch",
        "path-mkdir",
        "path-unlink",
        "path-rename",
        "path-replace",
        "path-symlink-to",
        "path-open-append",
        "builtin-open-write",
        "os-remove",
        "shutil-copy",
        "import-tempfile",
        "path-truncate",
        "path-chmod",
    ],
)
def test_nfr2_guard_detects_every_mutation_entry_point(tmp_path, snippet):
    """Every entry point on the mutation list, injected one at a time."""
    package = _copy_package(tmp_path)
    with (package / "types.py").open("a") as handle:
        handle.write("\n" + snippet)
    assert scan_write_violations(package) != [], f"guard blind to: {snippet!r}"


def test_nfr2_guard_does_not_flag_read_only_code(tmp_path):
    """A guard that fires on everything detects nothing.

    The shipped package is proven compliant by the acceptance test above; this
    pins the other half of the contract — reading the ledger, stat-ing a file,
    and string surgery stay legal outside the two GATE-7 surfaces.
    """
    package = _copy_package(tmp_path)
    with (package / "types.py").open("a") as handle:
        handle.write(
            "\n\ndef reads_only(path):\n"
            "    raw = path.read_bytes()\n"
            "    label = path.name.upper()\n"
            "    return path.stat().st_mtime, label, raw[:10]\n"
        )
    assert scan_write_violations(package) == []


def test_audit_store_only_writes_its_own_configured_paths():
    """The audit surface may write, but only to the paths it was handed.

    NFR-2's assertion is a *path* allowlist, not a "no writes" rule: the audit
    record, its daily backup, and the sync marker are the three permitted
    destinations, and they come from the store's constructor rather than from a
    constant buried in the module.

    The round-1 review called the previous version — a string grep for
    ``"/var/"`` and ``"/home/"`` — a grep, not an assertion. This walks the AST
    instead: every filesystem mutator in ``audit.py`` must be called on
    ``self.path``, ``self.backup_path`` or ``self.marker_path``.
    """
    source = pathlib.Path(_gate_package() / "audit.py").read_text()

    allowed = set(AUDIT_WRITE_DESTINATIONS)
    allowed |= _write_destination_aliases(ast.parse(source), AUDIT_WRITE_DESTINATIONS)

    sites = audit_write_sites(source)
    assert sites, "audit.py performs no filesystem writes at all — the scan itself is broken"
    for lineno, receiver, _call in sites:
        assert any(
            receiver == dest or receiver.startswith(f"{dest}.") for dest in allowed
        ), f"audit.py:{lineno} writes to {receiver!r}, outside the configured destinations"

    # The destinations themselves come from the constructor arguments, never
    # from a module constant.
    assert "self.path = Path(path)" in source
    assert "self.backup_path = Path(backup_path) if backup_path is not None else None" in source


def test_audit_path_allowlist_rejects_a_hard_coded_third_destination(tmp_path):
    """Negative test for the audit-surface assertion above.

    Inject the kind of write a well-meaning change might add — a hard-coded
    ops path — and prove the path allowlist refuses it rather than waving it
    through as "a write in the writing module".
    """
    package = _copy_package(tmp_path)
    with (package / "audit.py").open("a") as handle:
        handle.write(
            "\n\ndef sneaky():\n"
            '    target = Path("/var/lib/ayumi/stray.jsonl")\n'
            '    target.write_text("x")\n'
        )

    injected = (package / "audit.py").read_text()
    allowed = set(AUDIT_WRITE_DESTINATIONS)
    allowed |= _write_destination_aliases(ast.parse(injected), AUDIT_WRITE_DESTINATIONS)
    sites = audit_write_sites(injected)
    stray = [site for site in sites if not any(
        site[1] == dest or site[1].startswith(f"{dest}.") for dest in allowed
    )]
    assert stray, "a hard-coded destination passed the audit path allowlist"


def _outbound_sites(package: pathlib.Path, *, allowed: tuple[str, ...]) -> list[tuple[str, int, str]]:
    """``(module, lineno, receiver)`` for writes outside the named destinations."""
    strays: list[tuple[str, int, str]] = []
    for path in sorted(package.glob("*.py")):
        sites = audit_write_sites(path.read_text())
        for lineno, receiver, _call in sites:
            if not any(receiver == dest or receiver.startswith(f"{dest}.") for dest in allowed):
                strays.append((path.name, lineno, receiver))
    return strays


def test_outbox_store_only_writes_its_own_path():
    """The outbox surface may write, but only to the path it was handed.

    Being in ``ALLOWED_WRITE_MODULES`` exempts a module from the blanket ban; it
    does not exempt it from the *path* allowlist. Without this, the S3 module
    would have been waved through as "a writing module" and the fence would
    have stopped at the module boundary — which is the same grep-not-an-assertion
    failure the audit path allowlist was written to close.
    """
    source = (pathlib.Path(_gate_package()) / "outbox.py").read_text()
    sites = audit_write_sites(source)
    assert sites, "outbox.py performs no filesystem writes at all — the scan itself is broken"

    allowed_destinations = set(OUTBOX_WRITE_DESTINATIONS)
    allowed_destinations |= _write_destination_aliases(
        ast.parse(source), OUTBOX_WRITE_DESTINATIONS
    )

    strays = [
        (lineno, receiver)
        for lineno, receiver, _call in sites
        if not any(
            receiver == dest or receiver.startswith(f"{dest}.")
            for dest in allowed_destinations
        )
    ]
    assert not strays, f"outbox.py writes outside its configured path: {strays}"

    # The destination comes from the constructor argument, never a module constant.
    assert "self.path = Path(path)" in source
    assert "self.backup_path" not in source, (
        "the outbox gained a backup destination; GATE-7 allows exactly one outbox record"
    )


def test_outbox_path_allowlist_rejects_a_second_destination(tmp_path):
    """Negative test: a plausible extra destination must be refused, not tolerated."""
    package = _copy_package(tmp_path)
    with (package / "outbox.py").open("a") as handle:
        handle.write(
            "\n\ndef sneaky():\n"
            '    index = Path("/var/lib/ayumi/outbox.index")\n'
            '    index.write_text("x")\n'
        )

    strays = _outbound_sites(package, allowed=OUTBOX_WRITE_DESTINATIONS)
    assert strays, "a second outbox write destination passed the path allowlist"
