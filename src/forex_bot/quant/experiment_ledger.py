#!/usr/bin/env python3
"""Experiment ledger v1 wrapper (REQ ate-7, pilot C1).

Append-only JSONL ledger of experiment runs at
``data/research/experiment_ledger.jsonl``.

Design (frozen, 2026-10-25):
  * ``attempt_started`` is written BEFORE the wrapped command is invoked.
  * Terminal events: ``completed`` | ``failed`` | ``interrupted``.
  * A hard process crash leaves no terminal event; the reconciler
    (scripts/reconcile_experiment_ledger.py) reports such orphans as
    ``outcome_unknown`` — never invented.
  * Run IDs are idempotent: sha256(script name + params hash + launch uuid).
    Retries with the same launch uuid reuse the same run_id.

Stdlib only. Opt-in: scripts are wrapped via

    python -m forex_bot.quant.experiment_ledger wrap [--experiment-id ID] -- <cmd...>

No source changes to wrapped scripts. Ledger fields (core-6 + extras):
    schema_version, experiment_id, run_id, code_commit, dataset_id,
    dataset_fingerprint, config_hash, result_ref, result_hash, status,
    ts (UTC ISO-8601), event, argv.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import signal
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

from utils.pip_value import pip_value_for_symbol

SCHEMA_VERSION = 1
REPO_ROOT = Path(__file__).resolve().parents[3]
LEDGER_PATH = REPO_ROOT / "data" / "research" / "experiment_ledger.jsonl"
RUNS_DIR = REPO_ROOT / "data" / "research" / "runs"

TERMINAL_EVENTS = ("completed", "failed", "interrupted")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _code_commit() -> str:
    try:
        out = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=REPO_ROOT,
            capture_output=True, text=True, check=True, timeout=10,
        )
        return out.stdout.strip()
    except Exception:
        return "unknown"


def make_run_id(script_name: str, params_hash: str, launch_uuid: str) -> str:
    payload = f"{script_name}|{params_hash}|{launch_uuid}"
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


def _append_row(row: dict) -> None:
    LEDGER_PATH.parent.mkdir(parents=True, exist_ok=True)
    with LEDGER_PATH.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, sort_keys=True) + "\n")


def _base_row(*, event: str, experiment_id: str, run_id: str, argv: list[str],
              dataset_id: str, dataset_fingerprint: str, config_hash: str,
              result_ref: str, result_hash: str, status: str) -> dict:
    return {
        "schema_version": SCHEMA_VERSION,
        "ts": _utc_now_iso(),
        "event": event,
        "experiment_id": experiment_id,
        "run_id": run_id,
        "code_commit": _code_commit(),
        "dataset_id": dataset_id,
        "dataset_fingerprint": dataset_fingerprint,
        "config_hash": config_hash,
        "result_ref": result_ref,
        "result_hash": result_hash,
        "status": status,
        "argv": argv,
    }


def read_rows(path: Path = LEDGER_PATH) -> list[dict]:
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


# ---------------------------------------------------------------------------
# Run-preamble verification (fail-closed admission guard)
#
# Implements the M1 precondition from the experiment resourcing plan §0:
# 'XAUUSD pip-sizing fix performed and verified inside the run preamble
# (XAUUSD results invalid otherwise)'. A run-event row for XAUUSD (or any
# precious-metal alias) is admitted ONLY when the run's instrument pip
# sizing resolves via utils.pip_value.pip_value_for_symbol AND matches the
# recorded pip_size. Unverified or mismatched metal runs are REFUSED by
# raising BEFORE any row is written (fail-closed, not a warning).
#
# This composes with the upcoming full ledger re-instantiation (M3): stated
# run conditions are checked at admission time, per row.
# ---------------------------------------------------------------------------

#: Symbols whose pip sizing MUST be explicitly verified before a run row
#: is admitted (XAUUSD aliases + silver — the instruments the legacy price
#: heuristic corrupted).
_PIP_CRITICAL_SYMBOLS = frozenset(
    {"XAUUSD", "GOLD", "XAU", "XAGUSD", "SILVER", "XAG"}
)


class RunPreambleError(ValueError):
    """Raised when a run's stated pip sizing fails preamble verification."""


def verify_run_preamble(
    symbol: str | None, pip_size: float | None
) -> float | None:
    """Fail-closed run-preamble check on instrument pip sizing.

    Args:
        symbol: instrument name as stated by the run (case-insensitive;
            accepts aliases like ``"GOLD"`` or ``"xauusd"``). ``None`` means
            the run declares no instrument — nothing to verify.
        pip_size: the pip size the run recorded/states it used. ``None``
            means the run did not record its pip sizing (unverified).

    Returns:
        The resolved pip size from ``pip_value_for_symbol`` when a symbol is
        declared, else ``None``.

    Raises:
        RunPreambleError:
            * the symbol is a precious-metal instrument (XAUUSD/GOLD/...) and
              ``pip_size`` is ``None`` (unverified run), or
            * ``pip_size`` is recorded but does NOT match the symbol-resolved
              pip size (mismatched run).
    """
    if not symbol:
        return None
    normalized = symbol.strip().upper()
    resolved = pip_value_for_symbol(normalized)
    if pip_size is None:
        if normalized in _PIP_CRITICAL_SYMBOLS:
            raise RunPreambleError(
                f"Run preamble verification REFUSED: instrument '{normalized}' "
                f"requires verified pip sizing, but the run recorded none "
                f"(pip_size=None). Expected pip size {resolved}. Set the "
                f"run's recorded pip_size to the symbol-resolved value and "
                f"rerun; XAUUSD results are invalid otherwise (M1 "
                f"precondition, experiment resourcing plan §0)."
            )
        return resolved
    if not math.isclose(float(pip_size), resolved, rel_tol=0.0, abs_tol=1e-12):
        raise RunPreambleError(
            f"Run preamble verification REFUSED: run recorded "
            f"pip_size={pip_size} for instrument '{normalized}', but the "
            f"canonical lookup resolves {resolved}. Refusing admission; "
            f"stated run conditions must match the symbol-resolved pip "
            f"sizing (M1 precondition, experiment resourcing plan §0)."
        )
    return resolved


def admit_run_row(
    row: dict, *, symbol: str | None = None, pip_size: float | None = None
) -> dict:
    """Admit a run-event row after preamble verification (fail-closed).

    Verification happens BEFORE ``_append_row``: a refused run raises with
    ZERO rows written. An admitted row is annotated with the symbol-resolved
    pip size under ``verified_pip_size`` so downstream consumers (M3 ledger
    re-instantiation) can check stated run conditions at read time.
    """
    resolved = verify_run_preamble(symbol, pip_size)
    admitted = dict(row)
    if resolved is not None:
        admitted["verified_pip_size"] = resolved
        admitted["verified_symbol"] = symbol.strip().upper()
    _append_row(admitted)
    return admitted


def wrap(argv: list[str], *, experiment_id: str, dataset_id: str,
         dataset_fingerprint: str, symbol: str | None = None,
         pip_size: float | None = None) -> int:
    """Write attempt_started, then invoke argv; record terminal event.

    When ``symbol`` is provided, the run preamble is verified (fail-closed)
    BEFORE the attempt_started row is written: an unverified or mismatched
    XAUUSD/precious-metal run raises ``RunPreambleError`` with zero rows
    written (M1 precondition). """
    script_name = Path(argv[0]).name if argv else "unknown"
    params_json = json.dumps(argv, sort_keys=True)
    params_hash = hashlib.sha256(params_json.encode()).hexdigest()[:16]
    launch_uuid = str(uuid.uuid4())
    run_id = make_run_id(script_name, params_hash, launch_uuid)

    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    result_ref = str(RUNS_DIR / f"{run_id}.log")
    config_hash = params_hash  # config == full wrapped argv

    start_row = _base_row(
        event="attempt_started", experiment_id=experiment_id, run_id=run_id,
        argv=argv, dataset_id=dataset_id, dataset_fingerprint=dataset_fingerprint,
        config_hash=config_hash, result_ref=result_ref, result_hash="",
        status="running",
    )
    # ORDERING IS EXPLICIT: this write happens BEFORE the child is spawned,
    # and only after the run preamble has been verified (fail-closed:
    # a refused XAUUSD run raises here with ZERO rows written).
    admit_run_row(start_row, symbol=symbol, pip_size=pip_size)
    start_line_no = _count_lines()  # for ordering proof

    with open(result_ref, "w", encoding="utf-8") as log_fh:
        proc = subprocess.Popen(argv, cwd=REPO_ROOT, stdout=log_fh,
                                stderr=subprocess.STDOUT)
        term = {"event": None}

        def _on_sigterm(signum, frame):
            term["event"] = "interrupted"
            try:
                proc.send_signal(signum)
            except ProcessLookupError:
                pass

        prev = signal.signal(signal.SIGTERM, _on_sigterm)
        try:
            rc = proc.wait()
        except KeyboardInterrupt:
            term["event"] = "interrupted"
            try:
                proc.terminate()
                rc = proc.wait(timeout=10)
            except Exception:
                rc = proc.poll() if proc.poll() is not None else -1
        finally:
            signal.signal(signal.SIGTERM, prev)

    if term["event"] is None:
        event = "completed" if rc == 0 else "failed"
        status = "completed" if rc == 0 else f"failed_rc_{rc}"
    else:
        event = "interrupted"
        status = "interrupted"

    result_hash = ""
    p = Path(result_ref)
    if p.exists():
        result_hash = hashlib.sha256(p.read_bytes()).hexdigest()

    _append_row(_base_row(
        event=event, experiment_id=experiment_id, run_id=run_id, argv=argv,
        dataset_id=dataset_id, dataset_fingerprint=dataset_fingerprint,
        config_hash=config_hash, result_ref=result_ref,
        result_hash=result_hash, status=status,
    ))
    print(f"[experiment_ledger] run_id={run_id} event={event} "
          f"start_line={start_line_no} rc={rc}", file=sys.stderr)
    return 0 if event == "completed" else (rc if rc != 0 else 1)


def _count_lines() -> int:
    if not LEDGER_PATH.exists():
        return 0
    with LEDGER_PATH.open("rb") as fh:
        return sum(1 for _ in fh)


def reconcile(path: Path = LEDGER_PATH) -> dict:
    """Pair attempt_started rows with terminal events; report orphans."""
    rows = read_rows(path)
    starts: dict[str, dict] = {}
    terminals: dict[str, dict] = {}
    anomalies: list[dict] = []
    for i, row in enumerate(rows, start=1):
        ev = row.get("event")
        rid = row.get("run_id", "?")
        if ev == "attempt_started":
            if rid in starts:
                anomalies.append({"line": i, "run_id": rid,
                                  "issue": "duplicate attempt_started"})
            starts[rid] = {**row, "line": i}
        elif ev in TERMINAL_EVENTS:
            if rid in terminals:
                anomalies.append({"line": i, "run_id": rid,
                                  "issue": f"duplicate terminal {ev}"})
            terminals[rid] = {**row, "line": i}
        else:
            anomalies.append({"line": i, "run_id": rid,
                              "issue": f"unknown event {ev!r}"})

    pairs, orphans, lone_terminals = [], [], []
    for rid, s in starts.items():
        t = terminals.get(rid)
        if t is None:
            orphans.append({**s, "status": "outcome_unknown"})
        else:
            pairs.append((s, t))
    for rid, t in terminals.items():
        if rid not in starts:
            lone_terminals.append({**t, "status": "terminal_without_start"})

    return {
        "ledger_path": str(path),
        "total_rows": len(rows),
        "attempt_starts": len(starts),
        "terminal_events": len(terminals),
        "paired": len(pairs),
        "orphans_outcome_unknown": len(orphans),
        "lone_terminals": len(lone_terminals),
        "anomalies": anomalies,
        "pairs": pairs,
        "orphans": orphans,
        "lone_terminal_rows": lone_terminals,
    }


def format_report(rep: dict) -> str:
    lines = [
        "=== Experiment ledger reconciliation report ===",
        f"ledger: {rep['ledger_path']}",
        f"total rows:          {rep['total_rows']}",
        f"attempt_started:     {rep['attempt_starts']}",
        f"terminal events:     {rep['terminal_events']}",
        f"paired runs:         {rep['paired']}",
        f"orphans (outcome_unknown): {rep['orphans_outcome_unknown']}",
        f"terminals w/o start: {rep['lone_terminals']}",
        f"anomalies:           {len(rep['anomalies'])}",
        "",
        "run_id            | start_line | terminal      | terminal_line | status",
        "-" * 78,
    ]
    for s, t in rep["pairs"]:
        lines.append(f"{s['run_id']} | {s['line']:>10} | {t['event']:<12} | "
                     f"{t['line']:>13} | {t['status']}")
    for o in rep["orphans"]:
        lines.append(f"{o['run_id']} | {o['line']:>10} | {'--none--':<12} | "
                     f"{'--':>13} | outcome_unknown")
    for o in rep["lone_terminal_rows"]:
        lines.append(f"{o['run_id']} | {'--':>10} | {o['event']:<12} | "
                     f"{o['line']:>13} | terminal_without_start")
    for a in rep["anomalies"]:
        lines.append(f"ANOMALY line {a['line']}: {a['issue']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = argparse.ArgumentParser(
        prog="forex_bot.quant.experiment_ledger",
        description="Experiment ledger v1 wrapper (pilot C1).",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    w = sub.add_parser("wrap", help="Wrap a command with ledger tracking.")
    w.add_argument("--experiment-id", default="unspecified")
    w.add_argument("--dataset-id", default="unknown")
    w.add_argument("--dataset-fingerprint", default="")
    w.add_argument("command", nargs=argparse.REMAINDER)

    r = sub.add_parser("reconcile", help="Reconcile attempts vs terminals.")
    r.add_argument("--ledger", default=str(LEDGER_PATH))

    args = parser.parse_args(argv)
    if args.cmd == "wrap":
        cmd = args.command
        if cmd and cmd[0] == "--":
            cmd = cmd[1:]
        if not cmd:
            parser.error("wrap requires a command after --")
        fp = args.dataset_fingerprint
        if not fp:
            fp = hashlib.sha256(json.dumps(cmd, sort_keys=True).encode()).hexdigest()[:16]
        return wrap(cmd, experiment_id=args.experiment_id,
                    dataset_id=args.dataset_id, dataset_fingerprint=fp)
    rep = reconcile(Path(args.ledger))
    print(format_report(rep))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
