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
    ts (UTC ISO-8601), event, argv, and (M3) hypothesis_id, candidate,
    lane, and the stated run ``conditions`` record.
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

# ---------------------------------------------------------------------------
# M3: ledger re-instantiation + stated run conditions (card 831566b1).
# Experiment resourcing plan §0 precondition 1: every run records conditions
# (instrument, timeframe, window, costs, comparison threshold, code
# revision) and writes run-level events to a re-instantiated experiment
# ledger; identifier continuity hypothesis -> run -> registry (B3 I-09/I-10).
# ---------------------------------------------------------------------------

#: Event written exactly once by :func:`instantiate` on a fresh ledger.
LEDGER_INIT_EVENT = "ledger-instantiated"

#: Required top-level keys of a stated run-conditions record. The code
# revision is carried separately by the pre-existing ``code_commit`` field.
CONDITIONS_FIELDS = ("instrument", "timeframe", "window", "costs",
                     "comparison_threshold")
#: Required keys inside the ``window`` sub-object.
CONDITIONS_WINDOW_FIELDS = ("start", "end")
#: Required keys inside the ``costs`` sub-object.
CONDITIONS_COSTS_FIELDS = ("spread", "slippage", "commission")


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


def _append_row(row: dict, path: Path | None = None) -> None:
    path = LEDGER_PATH if path is None else path
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, sort_keys=True) + "\n")


def _base_row(*, event: str, experiment_id: str, run_id: str, argv: list[str],
              dataset_id: str, dataset_fingerprint: str, config_hash: str,
              result_ref: str, result_hash: str, status: str,
              hypothesis_id: str | None = None,
              candidate: str | None = None,
              lane: str | None = None) -> dict:
    return {
        "schema_version": SCHEMA_VERSION,
        "ts": _utc_now_iso(),
        "event": event,
        "experiment_id": experiment_id,
        "run_id": run_id,
        # M3 identifier continuity hypothesis -> run -> registry (B3
        # I-09/I-10): carried on EVERY event kind, start AND terminal,
        # with identical values within a run.
        "hypothesis_id": hypothesis_id,
        "candidate": candidate,
        "lane": lane,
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


class ConditionsIncomplete(ValueError):
    """Raised when a stated run-conditions record is missing fields.

    Fail-closed (M3, experiment resourcing plan §0 precondition 1): raised
    BEFORE any row is appended, exactly like the M1 pip guard. The run
    wrapper :func:`wrap` REQUIRES a complete conditions record.
    """


class LedgerCorruptionError(RuntimeError):
    """Ledger file is corrupted (garbage/partial line, rows without an
    init row, or duplicate init rows); appending would silently extend a
    broken ledger, so instantiate() refuses loudly."""


class LedgerNotInstantiated(RuntimeError):
    """Raised when a run is wrapped against a ledger that was never
    instantiated (card 88900271, review LOW: attempt_started coupling).

    Fail-loud and fail-CLOSED: :func:`wrap` refuses BEFORE any row is
    written and BEFORE the child process is spawned, so a run can never
    start on a ledger that lacks its ``ledger-instantiated`` init row
    (the init row is what makes the ledger's rows interpretable: schema
    version, code commit, instantiation point).

    Fix: call :func:`instantiate` (idempotent) on the same ledger path
    first -- ``python -m forex_bot.quant.experiment_ledger instantiate``.
    """


def validate_conditions(conditions: dict | None) -> dict:
    """Validate a stated run-conditions record; return a canonical copy.

    Required shape (all values non-None; the code revision is carried
    separately by ``code_commit`` on every row):

    * ``instrument``: str
    * ``timeframe``: str
    * ``window``: ``{"start": ..., "end": ...}``
    * ``costs``: ``{"spread": ..., "slippage": ..., "commission": ...}``
    * ``comparison_threshold``: number

    Raises:
        ConditionsIncomplete: ``conditions`` is ``None`` or any required
            field (top-level or nested) is missing or ``None``.
    """
    if conditions is None:
        raise ConditionsIncomplete(
            "Stated run conditions REQUIRED (M3, experiment resourcing "
            "plan §0): pass a conditions record with instrument, "
            "timeframe, window {start, end}, costs {spread, slippage, "
            "commission}, comparison_threshold (code revision is carried "
            "by code_commit)."
        )
    if not isinstance(conditions, dict):
        raise ConditionsIncomplete(
            f"conditions must be a dict, got {type(conditions).__name__}."
        )
    missing = [f for f in CONDITIONS_FIELDS if f not in conditions]
    if missing:
        raise ConditionsIncomplete(
            f"Stated run conditions incomplete: missing {missing} "
            f"(required: {list(CONDITIONS_FIELDS)})."
        )
    for field in CONDITIONS_FIELDS:
        if conditions[field] is None:
            raise ConditionsIncomplete(
                f"Stated run conditions incomplete: {field!r} is None."
            )
    window = conditions["window"]
    if not isinstance(window, dict):
        raise ConditionsIncomplete(
            "conditions['window'] must be a dict, got "
            f"{type(window).__name__}."
        )
    for sub in CONDITIONS_WINDOW_FIELDS:
        if sub not in window or window[sub] is None:
            raise ConditionsIncomplete(
                f"Stated run conditions incomplete: window missing "
                f"{sub!r} (required: {list(CONDITIONS_WINDOW_FIELDS)})."
            )
    costs = conditions["costs"]
    if not isinstance(costs, dict):
        raise ConditionsIncomplete(
            "conditions['costs'] must be a dict, got "
            f"{type(costs).__name__}."
        )
    for sub in CONDITIONS_COSTS_FIELDS:
        if sub not in costs or costs[sub] is None:
            raise ConditionsIncomplete(
                f"Stated run conditions incomplete: costs missing "
                f"{sub!r} (required: {list(CONDITIONS_COSTS_FIELDS)})."
            )
    return {
        "instrument": conditions["instrument"],
        "timeframe": conditions["timeframe"],
        "window": {k: window[k] for k in CONDITIONS_WINDOW_FIELDS},
        "costs": {k: costs[k] for k in CONDITIONS_COSTS_FIELDS},
        "comparison_threshold": conditions["comparison_threshold"],
    }


def _read_lines_strict(path: Path) -> list[dict]:
    """Parse the ledger fail-closed: unparseable/partial lines raise."""
    rows: list[dict] = []
    text = path.read_text(encoding="utf-8")
    for i, line in enumerate(text.splitlines(), start=1):
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError as exc:
            raise LedgerCorruptionError(
                f"Ledger {path} corrupted at line {i} (unparseable/partial "
                f"line: {exc.msg}); refusing to append after garbage. "
                f"Inspect/repair the file before any further writes."
            ) from exc
        if not isinstance(row, dict) or "event" not in row:
            raise LedgerCorruptionError(
                f"Ledger {path} corrupted at line {i} (not a row with an "
                "'event' key); refusing to append after garbage."
            )
        rows.append(row)
    return rows


def instantiate(path: Path | None = None,
                *, code_commit: str | None = None) -> dict:
    """Instantiate the experiment ledger (idempotent, fail-closed).

    M3 (card 831566b1): on a fresh (missing/empty) ledger, writes exactly
    ONE ``ledger-instantiated`` init row carrying ``schema_version``,
    ``ts`` and ``code_commit``. On an existing ledger with a valid init
    row this is a NO-OP returning the current state. Never appends after
    garbage: corrupted/partial lines, rows without an init row, or
    duplicate init rows raise :class:`LedgerCorruptionError` loudly.

    Returns:
        ``{"status": "instantiated" | "already-instantiated",
        "path": str, "code_commit": str, "init_row_count": int,
        "total_rows": int}``.
    """
    path = LEDGER_PATH if path is None else path
    commit = code_commit if code_commit is not None else _code_commit()
    if path.exists() and path.stat().st_size > 0:
        rows = _read_lines_strict(path)
        init_rows = [r for r in rows if r.get("event") == LEDGER_INIT_EVENT]
        if len(init_rows) > 1:
            raise LedgerCorruptionError(
                f"Ledger {path} has {len(init_rows)} "
                f"'{LEDGER_INIT_EVENT}' rows; exactly one is allowed."
            )
        if not init_rows:
            raise LedgerCorruptionError(
                f"Ledger {path} has {len(rows)} rows but no "
                f"'{LEDGER_INIT_EVENT}' init row; will not append an init "
                f"row after un-instantiated rows."
            )
        return {
            "status": "already-instantiated",
            "path": str(path),
            "code_commit": init_rows[0].get("code_commit", "unknown"),
            "init_row_count": 1,
            "total_rows": len(rows),
        }
    init_row = {
        "schema_version": SCHEMA_VERSION,
        "ts": _utc_now_iso(),
        "event": LEDGER_INIT_EVENT,
        "code_commit": commit,
    }
    _append_row(init_row, path)
    return {
        "status": "instantiated",
        "path": str(path),
        "code_commit": commit,
        "init_row_count": 1,
        "total_rows": 1,
    }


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
    row: dict, *, symbol: str | None = None, pip_size: float | None = None,
    conditions: dict | None = None,
) -> dict:
    """Admit a run-event row after preamble verification (fail-closed).

    Verification happens BEFORE ``_append_row``: a refused run raises with
    ZERO rows written. An admitted row is annotated with the symbol-resolved
    pip size under ``verified_pip_size`` so downstream consumers (M3 ledger
    re-instantiation) can check stated run conditions at read time.

    M3 (card 831566b1): when ``conditions`` is supplied it is validated
    first (``ConditionsIncomplete`` BEFORE any append — missing
    instrument/timeframe/window/costs/comparison_threshold fields are
    refused) and attached to the admitted row under ``conditions``.
    ``conditions=None`` keeps the raw M1 admission contract used by the M1
    pip-guard tests; the run wrapper :func:`wrap` always requires a
    complete conditions record.
    """
    validated = validate_conditions(conditions) if conditions is not None \
        else None
    resolved = verify_run_preamble(symbol, pip_size)
    admitted = dict(row)
    if validated is not None:
        admitted["conditions"] = validated
    if resolved is not None:
        admitted["verified_pip_size"] = resolved
        admitted["verified_symbol"] = symbol.strip().upper()
    _append_row(admitted)
    return admitted


def _assert_ledger_instantiated(path: Path) -> None:
    """Raise :class:`LedgerNotInstantiated` unless the ledger has a valid
    init row (card 88900271). Read-only; raises BEFORE any append."""
    if not path.exists() or path.stat().st_size == 0:
        raise LedgerNotInstantiated(
            f"Ledger {path} was never instantiated (no rows, no "
            f"'{LEDGER_INIT_EVENT}' init row). Call instantiate() "
            f"first: python -m forex_bot.quant."
            f"experiment_ledger instantiate --ledger {path}. Refusing to "
            f"write an attempt_started row onto an un-instantiated ledger."
        )
    rows = _read_lines_strict(path)
    init_rows = [r for r in rows if r.get("event") == LEDGER_INIT_EVENT]
    if not init_rows:
        raise LedgerNotInstantiated(
            f"Ledger {path} has {len(rows)} row(s) but no "
            f"'{LEDGER_INIT_EVENT}' init row. Call instantiate() first: "
            f"python -m forex_bot.quant.experiment_ledger instantiate "
            f"--ledger {path}. Refusing to write an attempt_started row "
            f"onto an un-instantiated ledger."
        )


def wrap(argv: list[str], *, experiment_id: str, dataset_id: str,
         dataset_fingerprint: str, symbol: str | None = None,
         pip_size: float | None = None, conditions: dict | None = None,
         hypothesis_id: str | None = None, candidate: str | None = None,
         lane: str | None = None) -> int:
    """Write attempt_started, then invoke argv; record terminal event.

    M3 (card 831566b1, experiment resourcing plan §0 precondition 1): a
    complete stated run-conditions record (instrument, timeframe, window
    {start, end}, costs {spread, slippage, commission}, comparison
    threshold — code revision via ``code_commit``) is REQUIRED at
    admission. Missing fields raise ``ConditionsIncomplete`` BEFORE any
    row is written and before the child process is spawned (fail-closed,
    same contract as the M1 pip guard). Identifier continuity fields
    (``hypothesis_id`` caller-supplied, ``candidate``, ``lane``) are
    carried on BOTH the start and the terminal row with identical values.

    When ``symbol`` is provided, the run preamble is verified (fail-closed)
    BEFORE the attempt_started row is written: an unverified or mismatched
    XAUUSD/precious-metal run raises ``RunPreambleError`` with zero rows
    written (M1 precondition).

    Ledger-init precondition (card 88900271): the ledger must already carry
    its ``ledger-instantiated`` init row, otherwise
    :class:`LedgerNotInstantiated` is raised BEFORE any row is written and
    BEFORE the child is spawned (zero rows, no child).  Call
    :func:`instantiate` (idempotent) on the same ledger path first.

    CALLER CONTRACT (card 88900271): experiment dispatch callers must pass
    ``full_window=True`` (the explicit full-window admission override) and
    ``effective_n_trials`` EXPLICITLY -- never ambient -- and must state the
    window they walked in the ledger's ``conditions`` record
    (``conditions['window'] = {'start': ..., 'end': ...}``), so the ledger
    row says which window the run actually covered.
    """
    # Conditions FIRST, before any mkdir/append/child spawn: an incomplete
    # record must leave ZERO rows and never launch the wrapped command.
    validated = validate_conditions(conditions)
    # M1 pip guard (precedence preserved): an unverified/mismatched
    # precious-metal run is refused with RunPreambleError and ZERO rows,
    # exactly as before this card.
    verify_run_preamble(symbol, pip_size)
    # Ledger-init precondition (card 88900271, review LOW): the ledger must
    # carry its 'ledger-instantiated' init row before ANY run row is written
    # and before the child process is spawned.  Fail-loud + fail-closed:
    # LedgerNotInstantiated is raised with ZERO rows written and NO child
    # launched; the message states the fix (call instantiate() first).
    _assert_ledger_instantiated(LEDGER_PATH)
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
        status="running", hypothesis_id=hypothesis_id, candidate=candidate,
        lane=lane,
    )
    # ORDERING IS EXPLICIT: this write happens BEFORE the child is spawned,
    # and only after the run preamble has been verified (fail-closed:
    # a refused XAUUSD run raises here with ZERO rows written).
    admit_run_row(start_row, symbol=symbol, pip_size=pip_size,
                  conditions=validated)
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

    admit_run_row(_base_row(
        event=event, experiment_id=experiment_id, run_id=run_id, argv=argv,
        dataset_id=dataset_id, dataset_fingerprint=dataset_fingerprint,
        config_hash=config_hash, result_ref=result_ref,
        result_hash=result_hash, status=status,
        hypothesis_id=hypothesis_id, candidate=candidate, lane=lane,
    ), symbol=symbol, pip_size=pip_size, conditions=validated)
    print(f"[experiment_ledger] run_id={run_id} event={event} "
          f"start_line={start_line_no} rc={rc}", file=sys.stderr)
    return 0 if event == "completed" else (rc if rc != 0 else 1)


def _count_lines() -> int:
    if not LEDGER_PATH.exists():
        return 0
    with LEDGER_PATH.open("rb") as fh:
        return sum(1 for _ in fh)


def reconcile(path: Path = LEDGER_PATH) -> dict:
    """Pair attempt_started rows with terminal events; report orphans.

    M3 (card 831566b1) extensions:
    * counts ``ledger-instantiated`` init rows and flags duplicates;
    * flags attempt_started runs whose rows lack a ``conditions`` record
      or a ``hypothesis_id`` (identifier continuity: hypothesis -> run
      -> registry, B3 I-09/I-10).
    """
    rows = read_rows(path)
    starts: dict[str, dict] = {}
    terminals: dict[str, dict] = {}
    init_rows = 0
    init_seen = False
    starts_without_init: list[str] = []
    anomalies: list[dict] = []
    for i, row in enumerate(rows, start=1):
        ev = row.get("event")
        rid = row.get("run_id", "?")
        if ev == LEDGER_INIT_EVENT:
            init_rows += 1
            init_seen = True
            if init_rows > 1:
                anomalies.append({"line": i, "run_id": "-",
                                  "issue": "duplicate ledger-instantiated "
                                           "init row"})
            continue
        if ev == "attempt_started":
            if rid in starts:
                anomalies.append({"line": i, "run_id": rid,
                                  "issue": "duplicate attempt_started"})
            if not init_seen:
                # Card 88900271 (review LOW): an attempt_started row recorded
                # BEFORE any ledger-instantiated init row -- the coupling
                # wrap() now refuses.  Reported, never silently ignored.
                starts_without_init.append(rid)
            if "conditions" not in row:
                anomalies.append({"line": i, "run_id": rid,
                                  "issue": "missing stated run conditions "
                                           "record"})
            if not row.get("hypothesis_id"):
                anomalies.append({"line": i, "run_id": rid,
                                  "issue": "missing hypothesis_id "
                                           "(identifier continuity)"})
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
        "init_rows": init_rows,
        "starts_without_init": len(starts_without_init),
        "starts_without_init_run_ids": starts_without_init,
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
        f"init rows:           {rep.get('init_rows', 0)}",
        f"starts w/o init:     {rep.get('starts_without_init', 0)}",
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
    w.add_argument("--symbol", default=None,
                   help="Instrument for run-preamble pip verification.")
    w.add_argument("--pip-size", type=float, default=None)
    w.add_argument("--hypothesis-id", default=None,
                   help="Identifier continuity: hypothesis (caller-supplied).")
    w.add_argument("--candidate", default=None,
                   help="Candidate-named row (mapped to strategies).")
    w.add_argument("--lane", default=None)
    w.add_argument("--conditions-json", default=None,
                   help="JSON stated run-conditions record REQUIRED (M3): "
                        "instrument, timeframe, window {start, end}, costs "
                        "{spread, slippage, commission}, "
                        "comparison_threshold.")
    w.add_argument("command", nargs=argparse.REMAINDER)

    i = sub.add_parser("instantiate",
                       help="Instantiate the ledger (idempotent, M3).")
    i.add_argument("--ledger", default=str(LEDGER_PATH))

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
        conditions = None
        if args.conditions_json:
            try:
                conditions = json.loads(args.conditions_json)
            except json.JSONDecodeError as exc:
                parser.error(f"--conditions-json is not valid JSON: {exc}")
        # conditions stays None when not supplied -> wrap() raises
        # ConditionsIncomplete (fail-closed M3 admission contract).
        return wrap(cmd, experiment_id=args.experiment_id,
                    dataset_id=args.dataset_id, dataset_fingerprint=fp,
                    symbol=args.symbol, pip_size=args.pip_size,
                    conditions=conditions,
                    hypothesis_id=args.hypothesis_id,
                    candidate=args.candidate, lane=args.lane)
    if args.cmd == "instantiate":
        state = instantiate(Path(args.ledger))
        print(json.dumps(state, sort_keys=True))
        return 0
    rep = reconcile(Path(args.ledger))
    print(format_report(rep))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
