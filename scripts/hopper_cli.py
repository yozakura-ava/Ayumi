#!/usr/bin/env python3
"""hopper_cli — thin facade over the hopper brief lifecycle (G-batch 1a).

Subcommands:
  parse      Parse Edge briefs into the Brief dataclass; appends exactly one
             'brief_parsed' row per parse to the lifecycle log.
  score      Parse + score briefs; appends one 'brief_parsed' + one 'scored'
             row per brief. Calibration mode is ON by default: nothing is
             ever promoted (roadmap W1 gate).
  rescore    Re-score the briefs named by sidecar rows (default: all of
             them); rows use the 'rescored' event. Briefs whose file is
             missing are reported on stderr ("SKIP ...: brief file
             missing"), never skipped silently.
  kill-list  List kill-date triggers from sidecar rows (display only; the
             §5.3 evaluator is G1b).
  emit-grid  G6 tournament re-combiner (G-batch 2-G6, card a697eeb9):
             recombine wave receipts + survivor families into a
             run_fanout-compatible expansion grid with a pinned seed;
             optionally drop the queue envelope (--envelope-out).
  claim-batch Card aa416d80: claim ONE hypothesis batch on a SCRATCH queue
             (--queue-dir, required) and run it intake -> validate ->
             score -> receipt. The live data/hopper-queue is never used.

The strict §5.1 lint stays in scripts/hopper_lint.py (opt-in here via
--lint for generator-emitted briefs only — memo F1). Run from the repo or
worktree root; paths default relative to it.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "src" / "forex_bot"))

from forex_bot.hopper import edge_adapter  # noqa: E402
from forex_bot.hopper.generators import g6_tournament  # noqa: E402
from forex_bot.hopper.brief_schema import BriefLintError  # noqa: E402
from forex_bot.hopper.edge_adapter import EdgeParseError  # noqa: E402
from forex_bot.hopper.log import HopperLog  # noqa: E402


def _add_common(ap: argparse.ArgumentParser) -> None:
    ap.add_argument(
        "--sidecar",
        default=edge_adapter.HOPPER_LOG_PATH,
        help="brief-lifecycle log supplying sidecar rows (default: %(default)s)",
    )
    ap.add_argument(
        "--log",
        default=edge_adapter.HOPPER_LOG_PATH,
        help="lifecycle log to append action rows to (default: %(default)s)",
    )
    ap.add_argument("--no-log", action="store_true", help="dry run: append no rows")
    ap.add_argument("--edges", default=str(edge_adapter.EDGES_DIR), help="briefs directory")
    ap.add_argument("--now", default=None, help="pin scoring clock (ISO 8601; default: real now)")
    ap.add_argument("--json", action="store_true", help="machine-readable output")


def _parse_now(value: str | None) -> dt.datetime | None:
    if not value:
        return None
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))


def _resolve_log(args: argparse.Namespace) -> HopperLog | None:
    return None if args.no_log else HopperLog(args.log)


def _collect_targets(args: argparse.Namespace, sidecar_rows: dict) -> list[Path]:
    if args.briefs:
        return [Path(b) for b in args.briefs]
    edges = Path(args.edges)
    known = {Path(row["brief_path"]).name for row in sidecar_rows.values() if row.get("brief_path")}
    local = sorted(edges.glob("*-hypothesis.md"))
    if known:
        # Sidecar-known briefs first (canonical), then any other local briefs.
        prioritized = [p for p in local if p.name in known]
        rest = [p for p in local if p.name not in known]
        return prioritized + rest
    return local


def cmd_parse(args: argparse.Namespace) -> int:
    sidecar_rows = edge_adapter.load_sidecar_rows(args.sidecar)
    log = _resolve_log(args)
    failures = 0
    results = []
    for path in _collect_targets(args, sidecar_rows):
        try:
            brief = edge_adapter.parse_edge_brief_file(
                path, sidecar_rows=sidecar_rows, log=log, lint=args.lint
            )
        except (EdgeParseError, BriefLintError) as exc:
            print(f"FAIL {path}: {exc}", file=sys.stderr)
            failures += 1
            continue
        results.append(
            {
                "brief": brief.name,
                "path": brief.brief_path,
                "sections": len(brief.sections),
                "sidecar": bool(brief.sidecar),
                "initial_score": brief.initial_score,
                "lane": brief.lane,
                "author": brief.author,
            }
        )
        if not args.json:
            print(
                f"PARSE OK {brief.name} sections={len(brief.sections)} "
                f"sidecar={'yes' if brief.sidecar else 'no'} score={brief.initial_score}"
            )
    if args.json:
        print(json.dumps({"parsed": results, "failures": failures}, indent=2))
    return 2 if failures else 0


def cmd_score(args: argparse.Namespace, event: str = "scored") -> int:
    sidecar_rows = edge_adapter.load_sidecar_rows(args.sidecar)
    log = _resolve_log(args)
    now = _parse_now(args.now)
    failures = 0
    results = []
    for path in _collect_targets(args, sidecar_rows):
        try:
            brief = edge_adapter.parse_edge_brief_file(path, sidecar_rows=sidecar_rows, log=log)
        except EdgeParseError as exc:
            print(f"FAIL {path}: {exc}", file=sys.stderr)
            failures += 1
            continue
        breakdown = edge_adapter.score_edge_brief(
            brief, log=log, now=now, calibration_mode=not args.no_calibration, event=event
        )
        results.append(
            {
                "brief": brief.name,
                "total": round(breakdown.total, 4),
                "band": breakdown.band,
                "calibration": breakdown.calibration,
                "promoted": breakdown.promoted,
            }
        )
        if not args.json:
            print(
                f"{event.upper()} {brief.name} total={breakdown.total:.3f} "
                f"band={breakdown.band} promoted={breakdown.promoted}"
            )
    if args.json:
        print(json.dumps({"event": event, "scored": results, "failures": failures}, indent=2))
    return 2 if failures else 0


def cmd_rescore(args: argparse.Namespace) -> int:
    sidecar_rows = edge_adapter.load_sidecar_rows(args.sidecar)
    if not sidecar_rows:
        print("no sidecar rows found; nothing to re-score", file=sys.stderr)
        return 0
    log = _resolve_log(args)
    now = _parse_now(args.now)
    results = []
    rescored_paths: set[str] = set()
    for brief, breakdown in edge_adapter.rescore_from_sidecar(
        sidecar_rows,
        log=log,
        edges_dir=args.edges,
        now=now,
        calibration_mode=not args.no_calibration,
    ):
        rescored_paths.add(brief.brief_path or "")
        results.append(
            {
                "brief": brief.name,
                "total": round(breakdown.total, 4),
                "band": breakdown.band,
                "calibration": breakdown.calibration,
                "promoted": breakdown.promoted,
            }
        )
        if not args.json:
            print(
                f"RESCORED {brief.name} total={breakdown.total:.3f} "
                f"band={breakdown.band} promoted={breakdown.promoted}"
            )
    # LOW-1 (card 4bdde205 item 4): rescore_from_sidecar skips sidecar briefs
    # whose file is missing and its docstring defers the report to "the
    # caller" — this is that report. Name each skipped brief on stderr so a
    # rescore never narrows silently. Resolution mirrors the helper's own
    # path fallback (raw path, then <edges>/<name>).
    skipped_missing = sorted(
        str(row["brief_path"])
        for row in sidecar_rows.values()
        if row.get("event") == "brief_created"
        and row.get("brief_path")
        and str(row["brief_path"]) not in rescored_paths
        and not Path(str(row["brief_path"])).is_file()
        and not (Path(args.edges) / Path(str(row["brief_path"])).name).is_file()
    )
    for path in skipped_missing:
        print(f"SKIP {path}: brief file missing — not re-scored", file=sys.stderr)
    if args.json:
        print(
            json.dumps(
                {"event": "rescored", "rescored": results,
                 "skipped_missing": skipped_missing},
                indent=2,
            )
        )
    return 0


def cmd_kill_list(args: argparse.Namespace) -> int:
    sidecar_rows = edge_adapter.load_sidecar_rows(args.sidecar)
    entries = edge_adapter.kill_list(sidecar_rows)
    if args.json:
        print(json.dumps(entries, indent=2))
    else:
        for entry in entries:
            print(f"{entry['brief_id']} [{entry['lifecycle'] or '?'}] {entry['kill_trigger']}")
    return 0


def cmd_claim_batch(args: argparse.Namespace) -> int:
    """Card aa416d80 (RULE B): drive the scratch-queue claim path end to
    end. Prints the receipt path and exits 0; a missing/invalid batch
    exits non-zero with the reason on stderr and writes no receipt."""
    from forex_bot.hopper.runner import ScratchClaimRefusal, ScratchQueueRunner

    queue_dir = Path(args.queue_dir)
    if not queue_dir.is_dir():
        print(f"REFUSED: queue dir not found: {queue_dir}", file=sys.stderr)
        return 1
    try:
        runner = ScratchQueueRunner(queue_dir=queue_dir, python_bin=sys.executable)
        receipt_path = runner.claim_batch(args.batch_id)
    except ScratchClaimRefusal as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 1
    print(f"RECEIPT {receipt_path}")
    if not args.json:
        print(f"CLAIM OK {args.batch_id or '(next pending)'} receipt={receipt_path}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="hopper_cli", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_parse = sub.add_parser("parse", help="parse Edge briefs (one brief_parsed row each)")
    _add_common(p_parse)
    p_parse.add_argument("briefs", nargs="*", help="brief files (default: all docs/edges briefs)")
    p_parse.add_argument(
        "--lint",
        action="store_true",
        help="opt-in strict §5.1 lint (generator-emitted briefs only — memo F1)",
    )
    p_parse.set_defaults(func=cmd_parse)

    p_score = sub.add_parser("score", help="parse + score briefs (calibration ON by default)")
    _add_common(p_score)
    p_score.add_argument("briefs", nargs="*", help="brief files (default: all docs/edges briefs)")
    p_score.add_argument(
        "--no-calibration",
        action="store_true",
        help="disable calibration mode (post-W1-gate operation; default stays ON)",
    )
    p_score.set_defaults(func=cmd_score)

    p_rescore = sub.add_parser("rescore", help="re-score briefs named by sidecar rows")
    _add_common(p_rescore)
    p_rescore.add_argument(
        "--no-calibration",
        action="store_true",
        help="disable calibration mode (post-W1-gate operation; default stays ON)",
    )
    p_rescore.set_defaults(func=lambda a: cmd_rescore(a))

    p_kill = sub.add_parser("kill-list", help="list kill-date triggers from sidecar rows")
    _add_common(p_kill)
    p_kill.set_defaults(func=cmd_kill_list)

    p_emit = sub.add_parser(
        "emit-grid",
        help="G6 tournament re-combiner: emit a survivor-family expansion grid (pinned seed)",
    )
    g6_tournament.add_emit_arguments(p_emit)
    p_emit.set_defaults(func=g6_tournament.cmd_emit_grid)

    p_claim = sub.add_parser(
        "claim-batch",
        help="claim ONE hypothesis batch on a SCRATCH queue: intake -> "
             "validate -> score -> receipt (card aa416d80)",
    )
    p_claim.add_argument(
        "--queue-dir",
        required=True,
        help="scratch queue directory (REQUIRED; the live data/hopper-queue "
             "is never read for state nor written)",
    )
    p_claim.add_argument(
        "batch_id",
        nargs="?",
        default=None,
        help="batch id (stem of <queue-dir>/pending/<id>.json); default: "
             "claim the next pending batch",
    )
    p_claim.add_argument(
        "--json", action="store_true", help="machine-readable output"
    )
    p_claim.set_defaults(func=cmd_claim_batch)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
