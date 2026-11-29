#!/usr/bin/env python3
"""Tournament CLI — run strategies on a historical window, emit scorecard.

Card db04d5b5 (walking skeleton).  This is the only entry point for the
tournament harness.  The ``--smoke`` flag wires sane defaults so a fresh
clone with the in-worktree parquet / main-tree DuckDB produces a
deterministic scorecard on the first invocation.

Usage::

    python3 scripts/run_tournament.py --smoke
    python3 scripts/run_tournament.py --strategies srmr_plus bb_rsi_reversion --window 2024-06-03:2024-06-09
    python3 scripts/run_tournament.py --help
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

# Make the tournament module importable.  When invoked as a script from
# any CWD, prepend both ``src/`` (so ``tournament`` resolves) and
# ``src/forex_bot`` (so strategies.core_types resolves).  Mirrors the
# pythonpath declared in pytest.ini so ``--smoke`` produces the same
# import context as ``pytest``.
_HERE = Path(__file__).resolve()
_REPO = _HERE.parent.parent
for _p in (str(_REPO / "src"), str(_REPO / "src" / "forex_bot")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tournament import (  # noqa: E402
    STRATEGY_CLASS_MAP,
    TournamentEmptyWindow,
    TournamentHarness,
    render_console_table,
    render_scorecard_json,
)
from tournament.harness import (  # noqa: E402
    TournamentHoldoutViolation,
    resolve_default_worker_count,
)

# Imported from the submodule rather than the package re-exports: card
# 82b40a95's allowed_files cover scorecard.py + run_tournament.py, NOT
# tournament/__init__.py, so this must not go through a new package export.
from tournament.scorecard import ranking_ordering_statement  # noqa: E402

logger = logging.getLogger("ayumi.tournament.cli")


def _default_smoke_window() -> tuple[str, str]:
    """Resolve a deterministic smoke window anchored to dataset coverage.

    Card 82d33f73 (smoke parity): the prior USDJPY H1 5-day window
    (2024-06-03..09) is too short for SRMR+ warm-up, so every
    smoke run produced 0 signals and either raised TournamentNoSignals
    (host) or returned a silent `TOURNAMENT_OK rows=0` (node).  The
    silent path is the failure mode; the loud path was a config conflict.

    Card 74760935 (schema-adapter re-baseline): the previous pin
    (2024-01-01..2024-03-01) predates the rebuilt current-schema writer
    DB — XAUUSD H1 has 0 bars anywhere in 2024 there, so ``--smoke``
    was a guaranteed ``TournamentEmptyWindow`` exit 1 against any
    current-schema snapshot.  The pin moves to the data-present window
    2026-09-01..2026-11-01 (verified: 1009 XAUUSD H1 bars in the
    hash-pinned current-schema snapshot — see
    ``data/build-provenance/74760935-schema-adapter-evidence.txt``;
    the same window tsubaki's e4e9ffb8 smoke executions used against
    the legacy ``.bak`` artifact).  Window stays hardcoded (not
    computed) so re-runs are byte-identical.
    """
    return "2026-09-01", "2026-11-01"


def _parse_window(arg: str) -> tuple[str, str]:
    """Parse ``YYYY-MM-DD:YYYY-MM-DD`` (colon-separated)."""
    if ":" not in arg:
        raise argparse.ArgumentTypeError(
            f"--window expects 'YYYY-MM-DD:YYYY-MM-DD', got {arg!r}"
        )
    a, b = arg.split(":", 1)
    for part in (a, b):
        try:
            datetime.strptime(part, "%Y-%m-%d")
        except ValueError as exc:
            raise argparse.ArgumentTypeError(
                f"--window dates must be YYYY-MM-DD; got {part!r}: {exc}"
            ) from exc
    return a, b


def _per_item_skip_reason_lines(
    requested: list[str], run_meta: dict[str, dict]
) -> list[str]:
    """One explicit SKIP-REASON line per requested strategy that produced
    no scorecard row (card e4e9ffb8).

    The harness documents every attempted strategy in ``run_meta`` with
    ``skipped``/``reason``/``error``; the CLI's loud guards print one
    line per casualty so a zero-candidate or partial-skip run names
    each silently-dropped strategy instead of a single aggregate FATAL.
    """
    lines: list[str] = []
    for sid in requested:
        rm = run_meta.get(sid)
        if rm is None:
            lines.append(
                f"SKIP-REASON {sid}: no run_meta entry — strategy never executed"
            )
        elif rm.get("skipped"):
            reason = rm.get("reason", "unknown")
            detail = rm.get("error") or "(no detail)"
            lines.append(f"SKIP-REASON {sid}: {reason} — {detail}")
    return lines


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="run_tournament",
        description=(
            "Tournament harness — register ≥1 strategy, run on a historical window, "
            "emit a ranked scorecard (JSON + console) with FTMO-constraint columns."
        ),
    )
    parser.add_argument(
        "--strategies",
        nargs="+",
        default=list(STRATEGY_CLASS_MAP.keys()),
        metavar="STRATEGY_ID",
        help=(
            f"Strategy ids to run (default from STRATEGY_CLASS_MAP): "
            f"{', '.join(STRATEGY_CLASS_MAP)}.  Strategies run UNMODIFIED."
        ),
    )
    parser.add_argument(
        "--symbol",
        default="USDJPY",
        help=(
            "Bar symbol (default: USDJPY).  --smoke overrides to XAUUSD "
            "(card 82d33f73: --smoke needs ≥1-signal coverage inside its "
            "window; card 74760935 re-baselined that window to the "
            "data-present 2026-09-01..2026-11-01 slice of the "
            "current-schema DB)."
        ),
    )
    parser.add_argument(
        "--timeframe",
        default="H1",
        choices=["M3", "M5", "M15", "M30", "H1"],
        help=(
            "Bar timeframe (default H1).  Supported choices: M3, M5, M15, M30, H1.  "
            "Sub-hour choices (M3, M5) and M30 are wired for strategies that "
            "register at those timeframes; clean main currently ships H1 + M15 "
            "data and raises TournamentEmptyWindow if the DuckDB bars table "
            "lacks the requested timeframe."
        ),
    )
    parser.add_argument(
        "--window",
        type=_parse_window,
        default=None,
        help="Historical window 'YYYY-MM-DD:YYYY-MM-DD' (inclusive).  Default: smoke window.",
    )
    parser.add_argument(
        "--db-path",
        default=None,
        help=(
            "DuckDB bar source.  Default: auto-resolved via git worktree list "
            "(primary/main tree's data/ayumi_market.duckdb).  Override with $AYUMI_DUCKDB_PATH "
            "or this flag."
        ),
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Output JSON path (default: data/tournament/scorecard.json; --smoke overrides to scorecard_smoke.json).",
    )
    parser.add_argument(
        "--smoke",
        action="store_true",
        help=(
            "Smoke mode — wires defaults: 2 default strategies, XAUUSD H1, "
            "hardcoded 2026-09-01..2026-11-01 window (data-present in the "
            "current writer-schema DB; re-baselined from the pre-rebuild "
            "2024 pin per card 74760935), output to "
            "data/tournament/scorecard_smoke.json.  Intended for CI + "
            "first-run sanity checks (card 82d33f73 smoke-parity)."
        ),
    )
    parser.add_argument(
        "--candidates",
        default=None,
        metavar="PATH",
        help=(
            "Candidate artifact (card 6050b7f4): JSON list of "
            "{candidate_id, strategy_class, params, symbol, timeframe} OR the "
            "consolidated paper-gate retally dict (params auto-resolved from "
            "wave-run candidate files).  One scorecard row per candidate with "
            "candidate_id provenance in meta; per-candidate params injected "
            "into the strategy constructor.  Overrides --symbol/--timeframe/ "
            "--strategies; mutually exclusive with --smoke."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "With --candidates: ingest + resolve params + validate + CONSTRUCT "
            "every candidate strategy instance, print a summary (manifest to "
            "--output if given), then exit — NO bar data touched.  Loader-level "
            "check for artifacts whose bars are not imported yet (the 43-candidate "
            "M5 run waits on card 8e625c2c)."
        ),
    )
    parser.add_argument(
        "--workers",
        type=int,
        nargs="?",
        const=0,
        default=None,
        metavar="N",
        help=(
            "Evaluate strategies in N parallel worker processes (card "
            "4ce3261c: bars load ONCE, shared read-only, before the "
            "workers spawn — no per-worker DuckDB re-read; the merged "
            "scorecard is byte-identical to the sequential run).  Bare "
            "--workers auto-sizes to min(#strategies, 6) — GATEWAY CAP "
            "ONLY, no node/machine sizing.  --workers 1 forces the "
            "sequential in-process path.  Omit for the historical "
            "sequential default (existing consumers unchanged)."
        ),
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable DEBUG logging.",
    )
    return parser


def _resolve_output_path(args: argparse.Namespace) -> Path:
    """Resolve the JSON output path with --smoke default."""
    if args.output is not None:
        return Path(args.output)
    name = "scorecard_smoke.json" if args.smoke else "scorecard.json"
    return _REPO / "data" / "tournament" / name


# ── Candidates mode (card 6050b7f4) ──────────────────────────────────────────


def _candidates_dry_run(args: argparse.Namespace, specs) -> int:
    """Loader-level dry-run: ingest + resolve + validate + construct, no bars.

    Milestone m3's contract: the 43-candidate M5 RUN waits on card 8e625c2c,
    but the LOAD path must be verifiable today — every candidate ingests,
    resolves its grid param set, and CONSTRUCTS a real strategy instance with
    the injected params (construction is the injection proof: unknown keys
    raise in _build_strategy_instance).
    """
    from tournament.harness import _build_strategy_instance

    constructed = 0
    failures: list[tuple[str, str]] = []
    for spec in specs:
        try:
            _build_strategy_instance(
                spec.strategy_class,
                symbol=spec.symbol,
                param_overrides=spec.params,
            )
            constructed += 1
        except Exception as exc:  # noqa: BLE001 — dry-run reports, never dies
            failures.append((spec.candidate_id, f"{type(exc).__name__}: {exc}"))

    families = Counter(s.family or "(inline)" for s in specs)
    symbols = Counter(s.symbol for s in specs)
    print("=" * 72)
    print("  CANDIDATES DRY-RUN (loader-level — no bar data touched)")
    print("=" * 72)
    print(f"  Source:      {args.candidates}")
    print(f"  ingested:    {len(specs)}/{len(specs)} entries")
    print(f"  constructed: {constructed}/{len(specs)} strategy instances with injected params")
    print(f"  families:    {dict(sorted(families.items()))}")
    print(f"  symbols:     {dict(sorted(symbols.items()))}")
    print("  params provenance (first 5):")
    for s in specs[:5]:
        print(
            f"    {s.candidate_id:<40} {s.strategy_class:<12} "
            f"params={s.params} src={s.params_source}"
        )
    if len(specs) > 5:
        print(f"    ... +{len(specs) - 5} more (full manifest via --output)")

    if failures:
        for cid, err in failures:
            print(f"  FAIL {cid}: {err}", file=sys.stderr)
        print(
            f"CANDIDATES_DRY_RUN_FAIL constructed={constructed}/{len(specs)}",
            file=sys.stderr,
        )
        return 1

    if args.output:
        manifest = {
            "card": "6050b7f4-aef8-4456-90d3-d5d1d4fa3bfe",
            "generated_utc": datetime.now(timezone.utc).isoformat(),
            "source_file": str(Path(args.candidates).resolve()),
            "ingested": len(specs),
            "constructed": constructed,
            "candidates": [
                {**s.meta_block(), "stats": s.extra} for s in specs
            ],
        }
        out = Path(args.output)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(manifest, indent=2, sort_keys=True, default=str))
        print(f"Candidates manifest written to {out}")
    print(
        f"CANDIDATES_DRY_RUN_OK ingested={len(specs)}/{len(specs)} "
        f"constructed={constructed}/{len(specs)}"
    )
    return 0


def _run_candidates(parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    """--candidates full flow: one scorecard row per candidate (card 6050b7f4).

    Guard semantics mirror the --smoke/--strategies path (loud empty guard,
    per-item SKIP-REASON lines, partial-fail exit 1) so a candidates run can
    never silently drop a casualty; the labels name candidate ids instead of
    strategy ids.
    """
    from tournament.candidates import load_candidates_file
    from tournament.harness import (
        TournamentEmptyWindow,
        TournamentHarness,
        TournamentHoldoutViolation,
    )
    from tournament.scorecard import (
        Scorecard,
        ranking_ordering_statement,
        render_console_table,
        render_scorecard_json,
    )

    try:
        specs = load_candidates_file(args.candidates)
    except (ValueError, KeyError, json.JSONDecodeError) as exc:
        logger.error("candidates ingestion failed: %s", exc)
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    except FileNotFoundError as exc:
        logger.error("candidates file not found: %s", exc)
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    if args.dry_run:
        return _candidates_dry_run(args, specs)

    if args.window is None:
        parser.error(
            "--candidates full run requires --window YYYY-MM-DD:YYYY-MM-DD "
            "(each candidate carries its own symbol/timeframe; the window is "
            "the only shared selector)."
        )
    start_date, end_date = args.window

    requested_ids = [s.candidate_id for s in specs]
    rows = []
    row_owner: list[str] = []
    run_meta: dict[str, dict] = {}
    candidates_block: list[dict] = []
    for spec in specs:
        try:
            harness = TournamentHarness(
                strategy_ids=[spec.strategy_class],
                db_path=args.db_path,
                symbol=spec.symbol,
                timeframe=spec.timeframe,
                start_date=start_date,
                end_date=end_date,
                param_overrides_by_strategy={spec.strategy_class: spec.params},
            )
            sc = harness.run()
        except TournamentHoldoutViolation as exc:
            logger.error("candidate %s: holdout violation — %s", spec.candidate_id, exc)
            run_meta[spec.candidate_id] = {
                "strategy_class": spec.strategy_class,
                "signals": 0,
                "trades": 0,
                "skipped": True,
                "reason": "holdout_violation",
                "error": str(exc),
            }
            continue
        except TournamentEmptyWindow as exc:
            logger.error("candidate %s: empty window — %s", spec.candidate_id, exc)
            run_meta[spec.candidate_id] = {
                "strategy_class": spec.strategy_class,
                "signals": 0,
                "trades": 0,
                "skipped": True,
                "reason": "empty_window",
                "error": str(exc),
            }
            continue
        except FileNotFoundError as exc:
            logger.error("bar source missing: %s", exc)
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1

        rm = sc.meta.get("run_meta", {}).get(spec.strategy_class, {})
        if sc.rows:
            for row in sc.rows:
                row_owner.append(spec.candidate_id)
                rows.append(row)
            run_meta[spec.candidate_id] = {
                "strategy_class": spec.strategy_class,
                "signals": rm.get("signals", 0),
                "trades": rm.get("trades", 0),
                "skipped": False,
                "harness_meta": sc.meta.get("harness_meta", {}),
            }
        else:
            run_meta[spec.candidate_id] = {
                "strategy_class": spec.strategy_class,
                "signals": rm.get("signals", 0),
                "trades": rm.get("trades", 0),
                "skipped": True,
                "reason": rm.get("reason", "no_rows"),
                "error": rm.get("error", "harness produced no rows"),
            }
        candidates_block.append(spec.meta_block())

    scorecard = Scorecard(
        rows=rows,
        meta={
            "run_meta": run_meta,
            "candidates": candidates_block,
            "row_owner": row_owner,
            "harness_meta": {
                "mode": "candidates",
                "candidates_file": str(Path(args.candidates).resolve()),
                "window": f"{start_date}..{end_date}",
                "db_path": str(args.db_path) if args.db_path else "(auto-resolved)",
                "candidates_requested": len(specs),
            },
        },
    )

    # Loud empty guard (single source of truth: card 82d33f73 semantics).
    if not rows:
        fatal = (
            f"FATAL: candidate scorecard is empty (rows=0) — "
            f"candidates={len(specs)} window={start_date}..{end_date} "
            f"db={args.db_path or '(auto-resolved)'}. Check run_meta for "
            f"per-candidate skip reasons."
        )
        logger.error(fatal)
        print(fatal, file=sys.stderr)
        for line in _per_item_skip_reason_lines(requested_ids, run_meta):
            logger.error(line)
            print(line, file=sys.stderr)
        return 1

    # Console output
    print("=" * 72)
    print("  TOURNAMENT SCORECARD (candidates mode)")
    print("=" * 72)
    print(f"  Candidates:  {len(specs)} from {args.candidates}")
    print(f"  Window:      {start_date} → {end_date}")
    print(f"  Source:      {args.db_path or '(auto-resolved via worktree resolver)'}")
    print()
    print(f"  Ranking:   {ranking_ordering_statement(scorecard)}")
    print()
    print(render_console_table(scorecard))
    print()

    # JSON output + missing-artifacts guard (card e4e9ffb8 semantics).
    output_path = _resolve_output_path(args)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    payload = render_scorecard_json(scorecard)
    output_path.write_text(payload)
    print(f"Scorecard JSON written to {output_path}")
    try:
        artifact = json.loads(output_path.read_text(encoding="utf-8"))
        artifact_ok = isinstance(artifact.get("rows"), list)
    except (OSError, ValueError):
        artifact_ok = False
    if not artifact_ok:
        fatal = (
            f"FATAL: scorecard artifact missing or invalid after write — "
            f"path={output_path}."
        )
        logger.error(fatal)
        print(fatal, file=sys.stderr)
        return 1

    # DB persistence (card ad7f1c7e) — same opt-out as the standard path.
    from tournament.stats_persistence import persist_scorecard

    source_tag = f"tournament:candidates:{output_path.stem}"
    persisted = persist_scorecard(payload, source_tag)
    print(f"DB persistence: {persisted} new scorecard row(s) -> {source_tag}")

    # Partial-skip guard (card e4e9ffb8 semantics): rows >= 1 with any
    # skipped candidate exits 1 with per-candidate SKIP-REASON lines.
    skipped_lines = _per_item_skip_reason_lines(requested_ids, run_meta)
    if skipped_lines:
        for line in skipped_lines:
            logger.error(line)
            print(line, file=sys.stderr)
        partial = (
            f"TOURNAMENT_PARTIAL_FAIL rows={len(rows)} "
            f"skipped={len(skipped_lines)}/{len(specs)} candidates "
            f"window={start_date}..{end_date} — partial-skip guard."
        )
        logger.error(partial)
        print(partial, file=sys.stderr)
        return 1

    print(
        f"TOURNAMENT_OK rows={len(rows)} candidates={len(specs)} "
        f"top={rows[0].strategy_id if rows else 'NONE'} "
        f"return_pct={rows[0].return_pct if rows else 0.0:.2f}"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    level = "DEBUG" if args.verbose else "INFO"
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s :: %(message)s",
    )

    # Card 6050b7f4: candidates mode is its own flow (per-candidate symbol/
    # timeframe/params) and must never blend with the --smoke overrides.
    if args.candidates and args.smoke:
        parser.error("--candidates and --smoke are mutually exclusive (card 6050b7f4)")
    if args.candidates and args.workers is not None:
        # Card 4ce3261c: candidates mode builds ONE single-strategy harness
        # per candidate — parallel roster evaluation does not apply.  Loud
        # guard instead of silently ignoring the flag.
        parser.error(
            "--candidates and --workers are mutually exclusive (card "
            "4ce3261c: each candidate runs its own single-strategy harness)")
    if args.candidates:
        return _run_candidates(parser, args)

    # Apply --smoke default overrides
    window = args.window
    output_path = _resolve_output_path(args)
    if args.smoke:
        if window is None:
            window = _default_smoke_window()
        # Card 82d33f73: smoke now defaults to XAUUSD H1 (matches the
        # card's `xauusd-only` label) so the silent-empty vs fail-loud
        # divergence cannot manifest.  --smoke overrides BOTH symbol
        # AND window together (overriding one without the other would
        # break the smoke contract).
        args.symbol = "XAUUSD"
        # Constrain to two strategies even if STRATEGY_CLASS_MAP grows.
        smoke_ids = [sid for sid in ("srmr_plus", "bb_rsi_reversion") if sid in STRATEGY_CLASS_MAP]
        if not smoke_ids:
            smoke_ids = list(STRATEGY_CLASS_MAP.keys())[:2]
        args.strategies = smoke_ids

    if window is None:
        window = _default_smoke_window()
    start_date, end_date = window

    # Build the harness
    db_path: str | Path | None = args.db_path
    if db_path is None:
        # Pass through env override so resolve_default_duckdb_path honors it
        # (Harness picks up AYUMI_DUCKDB_PATH in its own resolver).
        pass

    harness = TournamentHarness(
        strategy_ids=list(args.strategies),
        db_path=db_path,
        symbol=args.symbol,
        timeframe=args.timeframe,
        start_date=start_date,
        end_date=end_date,
    )

    # Card 4ce3261c: --workers engages the parallel path ONLY when the
    # operator asked for it — explicit N >= 2, or bare --workers for the
    # gateway default min(#strategies, 6).  Omitted (or 1) keeps the
    # historical plain harness.run() call — existing consumers unchanged.
    workers = args.workers
    if workers == 0:
        workers = resolve_default_worker_count(len(harness.strategy_ids))
    try:
        if workers is not None and workers > 1:
            scorecard = harness.run(workers=workers)
        else:
            scorecard = harness.run()
    except TournamentHoldoutViolation as exc:
        # Card 6050b7f4 (m1 governance): distinct loud path for burnt-OOS
        # overlap — the operator must see WHY the run refused, not just a
        # generic empty-window error.
        logger.error("TournamentHoldoutViolation: %s", exc)
        print(f"HOLDOUT-VIOLATION: {exc}", file=sys.stderr)
        return 1
    except TournamentEmptyWindow as exc:
        logger.error("TournamentEmptyWindow: %s", exc)
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    except FileNotFoundError as exc:
        logger.error("File not found: %s", exc)
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    # Single source of truth for the silent-empty failure mode
    # (card 82d33f73, council binding #1, Kaito 2026-10-04).
    # The harness now skips strategies that produce 0 signals (rather
    # than raising), so the scorecard can be empty without an
    # exception.  When that happens the host's loud path AND the
    # node's silent path both converge on `scorecard.rows == []`;
    # this guard fails loud on BOTH by exiting non-zero with a FATAL
    # message naming the symbol/window/strategies attempted.
    if not scorecard.rows:
        attempted = ",".join(args.strategies) or "(none)"
        fatal = (
            f"FATAL: scorecard is empty (rows=0) — silent-empty failure mode. "
            f"symbol={args.symbol} timeframe={args.timeframe} "
            f"window={start_date}..{end_date} strategies=[{attempted}]. "
            f"Check run_meta for per-strategy skip reasons. "
            f"Refusing to print TOURNAMENT_OK with 0 rows (host+node parity guard)."
        )
        logger.error(fatal)
        print(fatal, file=sys.stderr)
        # Card e4e9ffb8: per-item reason lines — every requested strategy
        # that did not produce a row gets an explicit SKIP-REASON line,
        # so a zero-candidate run names each casualty individually.
        for line in _per_item_skip_reason_lines(
            list(args.strategies), scorecard.meta.get("run_meta", {})
        ):
            logger.error(line)
            print(line, file=sys.stderr)
        return 1

    # Console output
    print("=" * 72)
    print("  TOURNAMENT SCORECARD")
    print("=" * 72)
    meta = scorecard.meta
    harness_meta = meta.get("harness_meta", {})
    bars_loaded = harness_meta.get("bars_loaded", "?")
    print(f"  Window:      {start_date} → {end_date}  ({bars_loaded} bars)")
    print(f"  Symbol/TF:   {args.symbol}/{args.timeframe}")
    print(f"  Source:      {harness.source}")
    if meta.get("run_meta"):
        for sid, rm in sorted(meta["run_meta"].items()):
            if rm.get("skipped"):
                print(f"  {sid:<28} SKIPPED  ({rm.get('error', 'unknown')})")
            else:
                print(f"  {sid:<28} signals={rm.get('signals', 0):>4}   trades={rm.get('trades', 0):>4}")
    print()
    # Card 82b40a95 scope item 3: state the ordering's provenance BEFORE
    # the table, so an unranked single-window run can never be mistaken
    # for a leaderboard.  For the standalone CLI path (one window, no
    # per-trial series) this prints the explicit refusal.
    print(f"  Ranking:   {ranking_ordering_statement(scorecard)}")
    print()
    print(render_console_table(scorecard))
    print()

    # JSON output
    output_path.parent.mkdir(parents=True, exist_ok=True)
    payload = render_scorecard_json(scorecard)
    output_path.write_text(payload)
    print(f"Scorecard JSON written to {output_path}")

    # Card e4e9ffb8 (missing-artifacts guard): the scorecard JSON is the
    # run's primary artifact — verify it actually landed on disk, is
    # non-empty, and round-trips with a ``rows`` list.  A run whose
    # artifact did not materialise must not report green.
    try:
        artifact = json.loads(output_path.read_text(encoding="utf-8"))
        artifact_ok = isinstance(artifact.get("rows"), list)
    except (OSError, ValueError):
        artifact_ok = False
    if not artifact_ok:
        fatal = (
            f"FATAL: scorecard artifact missing or invalid after write — "
            f"path={output_path}. Refusing to report green without the "
            f"JSON artifact (card e4e9ffb8 missing-artifacts guard)."
        )
        logger.error(fatal)
        print(fatal, file=sys.stderr)
        return 1

    # DB persistence (card ad7f1c7e): thin fail-loud writer next to the JSON
    # emission.  Any persistence failure RAISES — never silently skipped.
    # Explicit opt-out only: $AYUMI_DISABLE_DB_PERSIST=1.
    from tournament.stats_persistence import persist_scorecard

    source_tag = f"tournament:{'smoke' if args.smoke else 'run'}:{output_path.stem}"
    persisted = persist_scorecard(payload, source_tag)
    print(f"DB persistence: {persisted} new scorecard row(s) -> {source_tag}")

    # Card e4e9ffb8 (partial-inputs guard): rows >= 1 but some requested
    # strategies were skipped.  The prior behaviour printed the SKIPPED
    # lines and still exited 0 with TOURNAMENT_OK — the exact partial-skip
    # false-green this card closes.  The evidence above (console table,
    # JSON artifact, persistence) still lands; the summary flips loud,
    # the exit is non-zero, and every casualty gets its own SKIP-REASON
    # line naming the per-item reason.
    skipped_lines = _per_item_skip_reason_lines(
        list(args.strategies), scorecard.meta.get("run_meta", {})
    )
    if skipped_lines:
        for line in skipped_lines:
            logger.error(line)
            print(line, file=sys.stderr)
        partial = (
            f"TOURNAMENT_PARTIAL_FAIL rows={len(scorecard.rows)} "
            f"skipped={len(skipped_lines)}/{len(args.strategies)} "
            f"symbol={args.symbol} timeframe={args.timeframe} "
            f"window={start_date}..{end_date} — partial-skip guard: "
            f"refusing TOURNAMENT_OK with skipped strategies "
            f"(card e4e9ffb8)."
        )
        logger.error(partial)
        print(partial, file=sys.stderr)
        return 1

    # Summary line for log scrapers
    print(
        f"TOURNAMENT_OK rows={len(scorecard.rows)} "
        f"top={scorecard.rows[0].strategy_id if scorecard.rows else 'NONE'} "
        f"return_pct={scorecard.rows[0].return_pct if scorecard.rows else 0.0:.2f}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
