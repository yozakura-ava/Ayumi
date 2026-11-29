"""B3 conversion CLI: lock → select → attempt → ledger → write-back (§3).

One cycle run over the REGISTERED hypotheses (``backlog_intake.load_hypotheses``
is the only input door — pre-registration is the entry ticket, ruling Q6):

    python3 scripts/rsi_v2/convert.py --cycle-id <id> \
        --backlog-dir data/rsi/backlog_v2 --tft-dir data/rsi/tft \
        --registry-path data/rsi/partition_registry.json \
        --out-dir <cycle workspace> \
        [--ledger-path ...] [--findings-store ...] [--run-id ...] [--now ...]

Per hypothesis: eligibility lock (cycle start, fail-loud) → greedy selection
on DISCOVERY only (every intermediate stack emitted) → the best non-inert
stack attempts conversion on EVALUATION only (clauses C1..C6) → one
``ayumi-conversion-ledger-row-v1`` row per outcome → findings-ledger v2
write-back with ``conversion_links``.

Honesty rules (§1.7/§10): zero registered hypotheses → ``no_eligible_
hypotheses`` report, exit 0 — attempt-less cycles are reported, never
fabricated. Refusal-class lock errors (no-population, span-ref) are listed
and the remaining hypotheses proceed; HALT-class errors (partition overlap,
floor drift, lock violation, duplicate lock) append a HALT row, block the
cycle (no further attempts, §8 L136) and exit non-zero.
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from rsi_v2 import artifacts as A  # noqa: E402
from rsi_v2 import backlog_intake  # noqa: E402
from rsi_v2 import contract as C  # noqa: E402
from rsi_v2 import conversion as CV  # noqa: E402
from rsi_v2 import conversion_ledger as CL  # noqa: E402
from rsi_v2 import eligibility as E  # noqa: E402
from rsi_v2 import filterlab as FL  # noqa: E402
from rsi_v2 import partitions as P  # noqa: E402
from rsi_v2 import scorecard as SC  # noqa: E402

#: lock-refusal phases that list the hypothesis and let the others proceed.
REFUSAL_PHASES = ("no-population", "span-ref")


def run_cycle(*, cycle_id: str, backlog_dir: Path, tft_dir: Path,
              registry_path: Path, out_dir: Path, ledger_path: Path,
              findings_store_path: Path, v1_path: Path | None = None,
              run_id: str | None = None, code_commit: str | None = None,
              now: datetime | None = None, rr_floor_hash: str | None = None,
              evaluate_fn=None) -> dict[str, Any]:
    """Run the conversion cycle; returns the run summary (also written to
    ``<out_dir>/runs/<run_id>/summary.json``). Exit code semantics for the
    CLI: 0 ok (including the honest empty cycle), 1 halted.

    ``rr_floor_hash``/``evaluate_fn`` are injectable for deterministic tests;
    production resolves the Owner-owned floor via ``stageb._rr_floor_anchor``.
    """
    now = now or datetime.now(timezone.utc)
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    run_id = run_id or f"{cycle_id}-{now.strftime('%Y%m%dT%H%M%SZ')}"
    code_commit = code_commit or E.resolve_code_commit(Path(__file__).parents[1])
    evaluate_fn = evaluate_fn or CV.evaluate

    hypotheses = [h for h in backlog_intake.load_hypotheses(Path(backlog_dir))
                  if h.get("status") == "registered"
                  and h.get("payload", {}).get("cycle_id") == cycle_id]
    hypotheses.sort(key=lambda h: h["hypothesis_id"])

    registry = P.load_registry(Path(registry_path)) if Path(registry_path).exists() \
        else P.empty_registry()
    rows: list[dict[str, Any]] = (list(C.iter_rows(Path(tft_dir)))
                                  if Path(tft_dir).exists() else [])

    ledger_rows: list[dict[str, Any]] = []
    per_hypothesis: list[dict[str, Any]] = []
    refusals: list[dict[str, Any]] = []
    halted = False
    halt_reason: str | None = None
    conversion_reads = {"n": 0}

    def counting_evaluate(**kwargs):
        conversion_reads["n"] += 1
        if rr_floor_hash is not None and "rr_floor_hash" not in kwargs:
            kwargs["rr_floor_hash"] = rr_floor_hash
        return evaluate_fn(**kwargs)

    def record(hyp, verdict, *, stack=None, lock=None, lock_path=None,
               attempt=None, failure=None, v2_verdict=None):
        def rel(p):
            # NFR-1: artifact refs are RELATIVE to the cycle workspace — row
            # bodies stay env-free and byte-identical across workspaces
            try:
                return str(Path(p).relative_to(Path(out_dir)))
            except ValueError:
                return str(p)

        row = CL.build_row(
            cycle_id=cycle_id, run_id=run_id, code_commit=code_commit,
            hypothesis=hyp, verdict=verdict,
            attempted_at_utc=now_iso, stack_id=stack["stack_id"] if stack else None,
            lock=lock, lock_path=rel(lock_path) if lock_path else None,
            attempt=attempt,
            failure_reason=failure,
            stack_ref=(f"stacks/{cycle_id}/{hyp['hypothesis_id']}/"
                       f"stack-{stack['stack_id']}.json") if stack else None)
        CL.append_row(Path(ledger_path), row)
        ledger_rows.append(row)
        CL.write_back(row, hyp, store_path=Path(findings_store_path),
                      v1_path=Path(v1_path) if v1_path else None, now=now)
        per_hypothesis[-1]["ledger_row_id"] = row["ledger_row_id"]
        per_hypothesis[-1]["verdict"] = v2_verdict or verdict
        return row

    for hyp in hypotheses:
        if halted:
            break  # §8 L136: NO further attempts after the cycle block
        hyp_id = hyp["hypothesis_id"]
        per_hypothesis.append({"hypothesis_id": hyp_id})

        # -- lock (cycle start) ------------------------------------------------
        try:
            lock, lock_path = E.create_lock(
                tft_dir=tft_dir, hypothesis=hyp, registry_path=registry_path,
                out_dir=out_dir, cycle_id=cycle_id, code_commit=code_commit,
                rr_floor_hash=rr_floor_hash or E.compute_rr_floor_hash(),
                now=now)
        except E.EligibilityLockError as exc:
            if exc.phase in REFUSAL_PHASES:
                refusals.append({"hypothesis_id": hyp_id, "phase": exc.phase,
                                 "reason": str(exc)})
                per_hypothesis[-1].update({"outcome": "refused",
                                           "phase": exc.phase})
                continue
            halted = True
            halt_reason = f"lock creation failed ({exc.phase}): {exc}"
            per_hypothesis[-1].update({"outcome": "HALT", "phase": exc.phase})
            record(hyp, "HALT", failure=halt_reason)
            break
        except P.PartitionError as exc:  # evaluation overlap at lock time
            halted = True
            halt_reason = f"partition violation at lock: {exc}"
            per_hypothesis[-1].update({"outcome": "HALT", "phase": "partition"})
            record(hyp, "HALT", failure=halt_reason)
            break
        per_hypothesis[-1]["lock_ref"] = str(lock_path)

        # -- select (DISCOVERY only) ------------------------------------------
        try:
            selection = FL.select_stack(rows=rows, header=C.open_tft(Path(tft_dir)),
                                        hypothesis=hyp, registry=registry,
                                        out_dir=out_dir, cycle_id=cycle_id,
                                        run_id=run_id, code_commit=code_commit)
        except (FL.SelectionPartitionError, FL.CompositionError) as exc:
            halted = True
            halt_reason = f"selection-side violation: {exc}"
            per_hypothesis[-1].update({"outcome": "HALT", "phase": "selection"})
            record(hyp, "HALT", lock=lock, lock_path=lock_path,
                   failure=halt_reason,
                   attempt={"evaluation_partition": lock["evaluation_sources"],
                            "paired_comparison": None, "clauses": None})
            break
        best = selection["best"]
        if best is None or best["selection"]["inert"]:
            # §4/§10 failure 1: INERT — loud row, NO evaluation read, counts in
            # the mortality denominator (Q8).
            record(hyp, "INERT", stack=best, lock=lock, lock_path=lock_path,
                   failure=("inert stack: removes nothing or expectancy_delta "
                            "≈ 0 on discovery (no evaluation read, Q8)"
                            if best is not None else
                            "no effective stack: greedy plateaued at the empty "
                            "stack (no candidate beat delta 0, Q5)"))
            continue

        # -- attempt (EVALUATION only) ----------------------------------------
        try:
            attempt = counting_evaluate(
                tft_dir=tft_dir, hypothesis=hyp, lock=lock, lock_path=lock_path,
                stack=best, registry_path=registry_path)
        except (P.PartitionError, E.EligibilityLockError, CV.FloorDriftError) as exc:
            halted = True
            halt_reason = f"{type(exc).__name__}: {exc}"
            per_hypothesis[-1].update({"outcome": "HALT",
                                       "phase": type(exc).__name__})
            record(hyp, "HALT", stack=best, lock=lock, lock_path=lock_path,
                   failure=halt_reason,
                   attempt={"evaluation_partition": lock["evaluation_sources"],
                            "paired_comparison": None, "clauses": None})
            break
        record(hyp, attempt["verdict"], stack=best, lock=lock,
               lock_path=lock_path, attempt=attempt,
               failure=attempt["failure_reason"])

    tally = CL.mortality_tally(ledger_rows)
    summary = {
        "run_id": run_id,
        "cycle_id": cycle_id,
        "code_commit": code_commit,
        "generated_at_utc": now_iso,
        "no_eligible_hypotheses": not hypotheses,
        "attempts": tally["attempts"],
        "converted": tally["converted"],
        "not_converted": tally["not_converted"],
        "inert": tally["inert"],
        "halted": tally["halted"],
        "mortality": tally["mortality"],
        "clause_failure_histogram": tally["clause_failure_histogram"],
        "cycle_blocked": halted,
        "halt_reason": halt_reason,
        "refusals": refusals,
        "hypotheses": per_hypothesis,
        "evaluation_reads": conversion_reads["n"],
        "ledger_path": str(ledger_path),
    }
    summary_path = Path(out_dir) / "runs" / run_id / "summary.json"
    A.write_json_atomic(summary_path, summary)
    A.write_checksum_sidecar(summary_path)
    summary["summary_path"] = str(summary_path)

    # -- B5-1 scorecard auto-emit (S4: every v2 cycle auto-emits; RSI2-9) --
    # ADDITIVE ONLY (card b97edb24): the cycle's own result is already
    # durable above; emission failure warns on stderr and never changes the
    # return value, exit code, or summary body of the existing path.
    try:
        scorecard_path = SC.emit_for_cycle(
            cycle_id=cycle_id, run_id=run_id, code_commit=code_commit,
            out_dir=out_dir, ledger_path=ledger_path,
            findings_store_path=findings_store_path, tft_dir=tft_dir,
            run_summary=summary, now=now)
        print(f"[scorecard] emitted -> {scorecard_path}")
    except Exception as exc:  # noqa: BLE001 — deliberate: additive hook must
        # not convert an emission failure into a cycle failure (zero behavior
        # change to existing paths; the warning is the loud trace).
        print(f"[scorecard] WARN emission failed (cycle result unaffected): "
              f"{exc}", file=sys.stderr)
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="RSI v2 B3 conversion cycle (lock -> select -> attempt "
                    "-> ledger -> write-back)")
    parser.add_argument("--cycle-id", required=True)
    parser.add_argument("--backlog-dir", required=True,
                        help="backlog v2 store (hypotheses.jsonl)")
    parser.add_argument("--tft-dir", required=True, help="tft_trade_v1 table dir")
    parser.add_argument("--registry-path", required=True,
                        help="ayumi-partition-registry-v1 file")
    parser.add_argument("--out-dir", required=True,
                        help="cycle workspace (locks/, stacks/, runs/)")
    parser.add_argument("--ledger-path", required=True,
                        help="conversion-ledger-<cycle>.jsonl (append-only)")
    parser.add_argument("--findings-store", required=True,
                        help="findings-ledger v2 jsonl (write-back)")
    parser.add_argument("--v1-path", default=None,
                        help="optional findings-ledger v1 (retest-clock source)")
    parser.add_argument("--run-id", default=None)
    parser.add_argument("--code-commit", default=None)
    parser.add_argument("--now", default=None,
                        help="ISO timestamp override (deterministic tests)")
    args = parser.parse_args(argv)

    now = datetime.fromisoformat(args.now.replace("Z", "+00:00")) if args.now \
        else None
    summary = run_cycle(
        cycle_id=args.cycle_id, backlog_dir=Path(args.backlog_dir),
        tft_dir=Path(args.tft_dir), registry_path=Path(args.registry_path),
        out_dir=Path(args.out_dir), ledger_path=Path(args.ledger_path),
        findings_store_path=Path(args.findings_store),
        v1_path=Path(args.v1_path) if args.v1_path else None,
        run_id=args.run_id, code_commit=args.code_commit, now=now)
    print(f"[convert] summary -> {summary['summary_path']}")
    print(f"[convert] attempts={summary['attempts']} "
          f"converted={summary['converted']} not_converted={summary['not_converted']} "
          f"inert={summary['inert']} halted={summary['halted']} "
          f"mortality={summary['mortality']}")
    if summary["no_eligible_hypotheses"]:
        print("[convert] no eligible hypotheses — honest empty cycle (exit 0)")
    if summary["cycle_blocked"]:
        print(f"[convert] CYCLE BLOCKED: {summary['halt_reason']}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
