"""kill_eval — deterministic §5.3 kill-date evaluator + 0.65 gate boundary (G1b).

Card ``e5b835e2-34d5-4233-a9d6-0affe8638329`` — Hopper G1b
(rin memo §4 G-batch 1b; design ``docs/roadmaps/strategy-factory/rd-hopper-engine-design.md``
§5.3 kill-date boolean grammar, §6.2 lifecycle, tenet 6 auditability).

Independent surface from G1a: imports ONLY modules already shipped on main
(``brief_schema``, ``scorer``, ``log``) — never ``edge_adapter``/``hopper_cli``.

Semantics
---------
Gate (card AC1/AC2): ``keep`` iff ``score >= AUTO_PROMOTE_THRESHOLD`` (0.65,
inclusive); ``margin = round(score - gate, 3)``. Boundary pinned: 0.649 = kill,
0.650 = keep, 0.651 = keep. No score available ⇒ verdict ``unscored`` (the gate
is never silently evaluated against a made-up score).

Trigger (§5.3): OR-combined predicates; ANY fired predicate ⇒ ``kill``
regardless of score. A predicate whose context values are missing or whose
session series is shorter than the requested window is ``unresolvable`` and
never fires (reported per-predicate). Malformed triggers raise
``KillTriggerLintError`` (a ``BriefLintError`` subclass carrying a message
list) — lint-style, never a traceback. ``AND``/``NOT`` conjunctions are
lint-style errors (memo scope: OR conjunctions).

Kill write path (memo G1b AC3): ``kill`` appends ONE ``brief_killed`` JSONL row
via the shipped ``HopperLog`` — log event + state flag only. Nothing under
``docs/edges/`` is moved, edited or deleted.

Determinism: verdicts are pure functions of (score, trigger, context, pinned
clock). ``--as-of`` is REQUIRED wherever a trigger is evaluated; the same
inputs with the same pinned clock produce byte-identical verdicts. Wall-clock
timestamps appear only inside log rows (runtime bookkeeping, never a verdict
input).

Accepted trigger text
---------------------
Both the full brief-file form (``trigger: date >= 2027-01-01``) and the bare
sidecar expression (``date >= 2027-01-01``, as stored by intake in
``data/research/hopper_log.jsonl``) are accepted; the ``trigger:`` prefix is
normalised before the shared grammar lint runs.

Grammar (superset of the §5.3 examples and the live wave-1 sidecar triggers)::

    expr      := predicate ( OR predicate )*
    predicate := date OP DATE
               | hopper_score_below ( NUM [, count = NUM ] )
               | NAME [ record_count ] OP VALUE
                     [ for NUM consecutive sessions ] [ per pair ]
                     [ { sessions | trades | bars | records } ]
    NAME      := dotted identifier (may include ``.record_count``/``.jsonl``)
    VALUE     := NUM | DATE | identifier
    OP        := >= | <= | == | != | > | <

Date literals are only valid on the ``date`` predicate; identifier values are
only valid with ``==``/``!=``. Everything else is a lint-style error.

Context resolution (``EvalContext``): ``metrics[name]`` (numeric, with
``<name>.record_count`` fallback), ``labels[name]`` (string, for ==/!=),
``series[name]`` (most-recent-last float list, required by
``for N consecutive sessions``), ``scores`` (most-recent-last, required by
``hopper_score_below``). ``per pair`` is an annotation: the metric value is
already whatever granularity the context supplies.

CLI::

    python -m forex_bot.hopper.kill_eval eval      --trigger "..." --as-of YYYY-MM-DD [--context ctx.json]
    python -m forex_bot.hopper.kill_eval score     [--brief P] [--score F] [--trigger T] [--as-of D] [--context C] [--log P]
    python -m forex_bot.hopper.kill_eval intake    [--dir docs/edges] [--log P] --as-of YYYY-MM-DD
    python -m forex_bot.hopper.kill_eval kill      --brief P [--score F] --as-of YYYY-MM-DD [--log P] [--dry-run]
    python -m forex_bot.hopper.kill_eval list      [--dir docs/edges] [--log P]
    python -m forex_bot.hopper.kill_eval status    [--dir docs/edges] [--log P]

Exit codes: 0 ok · 2 lint error (``LINT ERROR: ...`` on stderr, no traceback).
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import pathlib
import re
import sys
from dataclasses import dataclass, field
from typing import Any

from forex_bot.hopper.brief_schema import BriefLintError, lint_kill_trigger
from forex_bot.hopper.log import HopperLog
from forex_bot.hopper.scorer import AUTO_PROMOTE_THRESHOLD, triage_band

DEFAULT_LOG_PATH = "data/research/hopper_log.jsonl"
DEFAULT_BRIEF_DIR = "docs/edges"
GATE = AUTO_PROMOTE_THRESHOLD  # 0.65 — single source of truth (pinned by tests)

_KILL_EVENT = "brief_killed"
_UNIT_WORDS = r"(?:sessions|trades|bars|records)"

_IDENT = r"[A-Za-z_][A-Za-z0-9_.]*"
_NUM = r"\d+(?:\.\d+)?"
_DATE = r"\d{4}-\d{2}-\d{2}"
_OP = r">=|<=|==|!=|>|<"

_DATE_RE = re.compile(rf"^{_DATE}$")
_NUM_RE = re.compile(rf"^{_NUM}$")

_OR_SPLIT_RE = re.compile(r"\s+OR\s+")
_CONJ_TAIL_RE = re.compile(r"\s+(?:AND|NOT)\s+")

_FUNC_RE = re.compile(
    rf"^hopper_score_below\(\s*(?P<threshold>{_NUM})\s*"
    rf"(?:,\s*count\s*=\s*(?P<count>{_NUM})\s*)?\)$"
)

_PRED_RE = re.compile(
    rf"^(?P<name>{_IDENT})"
    rf"(?:\s+record_count)?"  # §5.3 annotation: "<name> record_count >= 1000"
    rf"(?:\s+(?P<op>{_OP})\s+(?P<value>{_NUM}|{_DATE}|{_IDENT})"
    rf"(?:\s+for\s+(?P<for_n>{_NUM})\s+consecutive\s+sessions)?"
    rf"(?:\s+(?:{_UNIT_WORDS}|per\s+pair))*"  # trailing annotations, any order
    rf")?$"
)


class KillTriggerLintError(BriefLintError):
    """A trigger cannot be parsed as a §5.3 boolean expression.

    Lint-style: carries ``errors`` (message list) exactly like
    ``BriefLintError`` — callers print it, they never crash on it.
    """


# ────────────────────────────── context ──────────────────────────────


@dataclass
class EvalContext:
    """Pinned evaluation context. Every field feeds a deterministic verdict."""

    today: _dt.date
    metrics: dict[str, float] = field(default_factory=dict)
    labels: dict[str, str] = field(default_factory=dict)
    series: dict[str, list[float]] = field(default_factory=dict)  # most-recent-last
    scores: list[float] = field(default_factory=list)  # most-recent-last


def context_from_mapping(data: dict[str, Any], as_of: _dt.date | None = None) -> EvalContext:
    """Build an :class:`EvalContext` from a plain mapping (JSON fixtures)."""
    today_raw = data.get("today")
    today = _dt.date.fromisoformat(str(today_raw)) if today_raw else as_of
    if today is None:
        raise ValueError("context needs 'today' or an explicit --as-of pinned clock")
    return EvalContext(
        today=today,
        metrics={k: float(v) for k, v in (data.get("metrics") or {}).items()},
        labels={k: str(v) for k, v in (data.get("labels") or {}).items()},
        series={k: [float(x) for x in v] for k, v in (data.get("series") or {}).items()},
        scores=[float(x) for x in (data.get("scores") or [])],
    )


# ────────────────────────────── parsing ──────────────────────────────


@dataclass
class Predicate:
    kind: str  # "date" | "metric" | "score_below"
    raw: str
    name: str | None = None
    op: str | None = None
    value: str | None = None
    for_n: float | None = None
    threshold: float | None = None  # score_below
    count: int = 1  # score_below


def _normalise_trigger(trigger: str) -> str:
    """Accept the brief-file form (``trigger: ...``) and the bare sidecar expression."""
    text = trigger.strip()
    if "trigger:" in text:
        return text
    return f"trigger: {text}"


def parse_trigger(trigger: str) -> list[Predicate]:
    """Parse a §5.3 trigger into predicates.

    Runs the shipped grammar lint first (single source of truth), then the
    structural parse. Raises ``KillTriggerLintError`` with a message list.
    """
    text = _normalise_trigger(trigger)
    lint_errors = lint_kill_trigger(text)
    if lint_errors:
        raise KillTriggerLintError(lint_errors)

    expr = text.split("trigger:", 1)[1].strip()
    errors: list[str] = []
    predicates: list[Predicate] = []

    if re.search(r"(?:^|\s)OR$", expr):
        raise KillTriggerLintError(["dangling 'OR' at end of expression"])
    fragments = [f.strip() for f in _OR_SPLIT_RE.split(expr) if f.strip()]
    if not fragments:
        raise KillTriggerLintError(["empty trigger expression"])

    for frag in fragments:
        if _CONJ_TAIL_RE.search(frag) or re.search(r"(?:^|\s)(?:AND|NOT)(?:\s|$)", frag):
            errors.append(
                f"unsupported conjunction in {frag!r}: grammar is OR-combined per §5.3"
            )
            continue
        func_m = _FUNC_RE.match(frag)
        if func_m:
            predicates.append(
                Predicate(
                    kind="score_below",
                    raw=frag,
                    threshold=float(func_m.group("threshold")),
                    count=int(float(func_m.group("count") or 1)),
                )
            )
            continue
        pred_m = _PRED_RE.match(frag)
        if not pred_m:
            errors.append(f"unparseable predicate: {frag!r}")
            continue
        name = pred_m.group("name")
        op = pred_m.group("op")
        value = pred_m.group("value")
        if op is None:
            errors.append(f"predicate {name!r} has no comparison (expected NAME OP VALUE)")
            continue
        kind = "date" if name in ("date", "today") else "metric"
        if kind == "date" and value is not None and not _DATE_RE.match(value):
            errors.append(
                f"date predicate requires a YYYY-MM-DD literal, got {value!r} in {frag!r}"
            )
            continue
        if value is not None and _DATE_RE.match(value) and kind != "date":
            errors.append(f"date literal only supported on the 'date' predicate: {frag!r}")
            continue
        if value is not None and _IDENT_RE_FULL(value) and op not in ("==", "!="):
            errors.append(
                f"ordering operator {op!r} on identifier value {value!r} is not evaluable: {frag!r}"
            )
            continue
        predicates.append(
            Predicate(
                kind=kind,
                raw=frag,
                name=name,
                op=op,
                value=value,
                for_n=float(pred_m.group("for_n")) if pred_m.group("for_n") else None,
            )
        )

    if errors:
        raise KillTriggerLintError(errors)
    return predicates


def _IDENT_RE_FULL(text: str) -> bool:
    return bool(re.match(rf"^{_IDENT}$", text))


# ───────────────────────────── evaluation ─────────────────────────────


@dataclass
class PredicateResult:
    expr: str
    fired: bool | None  # None = unresolvable
    status: str  # "fired" | "not_fired" | "unresolvable"
    detail: str


@dataclass
class TriggerResult:
    predicates: list[PredicateResult]
    fired: bool
    unresolvable: list[str]
    fired_names: list[str]


def _cmp(op: str, left: float, right: float) -> bool:
    if op == ">=":
        return left >= right
    if op == "<=":
        return left <= right
    if op == "==":
        return left == right
    if op == "!=":
        return left != right
    if op == ">":
        return left > right
    if op == "<":
        return left < right
    raise KillTriggerLintError([f"unknown operator: {op!r}"])


def _resolve_number(ctx: EvalContext, name: str) -> float | None:
    if name in ctx.metrics:
        return ctx.metrics[name]
    if name.endswith(".record_count"):
        base = name[: -len(".record_count")]
        if base in ctx.metrics:
            return ctx.metrics[base]
    if f"{name}.record_count" in ctx.metrics:
        return ctx.metrics[f"{name}.record_count"]
    if name in ctx.series and ctx.series[name]:
        return ctx.series[name][-1]
    return None


def _eval_predicate(pred: Predicate, ctx: EvalContext) -> PredicateResult:
    if pred.kind == "date":
        right = _dt.date.fromisoformat(str(pred.value))
        fired = _cmp_date(str(pred.op), ctx.today, right)
        return PredicateResult(pred.raw, fired, "fired" if fired else "not_fired",
                               f"today={ctx.today.isoformat()} {pred.op} {pred.value}")

    if pred.kind == "score_below":
        n = pred.count
        if len(ctx.scores) < n:
            return PredicateResult(
                pred.raw, None, "unresolvable",
                f"need {n} consecutive recent score(s), context has {len(ctx.scores)}",
            )
        window = ctx.scores[-n:]
        threshold = pred.threshold if pred.threshold is not None else 0.0
        fired = all(s < threshold for s in window)
        return PredicateResult(
            pred.raw, fired, "fired" if fired else "not_fired",
            f"last {n} score(s) {window} < {threshold}",
        )

    # metric predicate
    name = str(pred.name)
    op = str(pred.op)
    value = str(pred.value)

    if pred.for_n is not None:
        series = ctx.series.get(name)
        if not series or len(series) < int(pred.for_n):
            return PredicateResult(
                pred.raw, None, "unresolvable",
                f"series '{name}' missing or shorter than {int(pred.for_n)} sessions",
            )
        window = series[-int(pred.for_n):]
        fired = all(_cmp(op, s, float(value)) for s in window)
        return PredicateResult(
            pred.raw, fired, "fired" if fired else "not_fired",
            f"{name} {op} {value} held for last {int(pred.for_n)} sessions: {window}",
        )

    if _IDENT_RE_FULL(value):  # identifier compare (== / != only; parse enforces)
        left = ctx.labels.get(name)
        if left is None:
            return PredicateResult(pred.raw, None, "unresolvable", f"no label for '{name}'")
        right = ctx.labels.get(value, value)
        fired = (left == right) if op == "==" else (left != right)
        return PredicateResult(pred.raw, fired, "fired" if fired else "not_fired",
                               f"{name}={left!r} {op} {right!r}")

    resolved = _resolve_number(ctx, name)
    if resolved is None:
        return PredicateResult(pred.raw, None, "unresolvable", f"no context value for '{name}'")
    fired = _cmp(op, resolved, float(value))
    return PredicateResult(pred.raw, fired, "fired" if fired else "not_fired",
                           f"{name}={resolved} {op} {value}")


def _cmp_date(op: str, left: _dt.date, right: _dt.date) -> bool:
    if op == ">=":
        return left >= right
    if op == "<=":
        return left <= right
    if op == "==":
        return left == right
    if op == "!=":
        return left != right
    if op == ">":
        return left > right
    if op == "<":
        return left < right
    raise KillTriggerLintError([f"unknown operator: {op!r}"])


def evaluate_trigger(trigger: str, ctx: EvalContext) -> TriggerResult:
    """Deterministically evaluate a trigger against a pinned context.

    Malformed triggers raise ``KillTriggerLintError`` (lint-style). Unresolvable
    predicates never fire; they are reported individually.
    """
    results = [_eval_predicate(p, ctx) for p in parse_trigger(trigger)]
    fired_names = [r.expr for r in results if r.fired is True]
    unresolvable = [r.detail for r in results if r.fired is None]
    return TriggerResult(results, bool(fired_names), unresolvable, fired_names)


# ─────────────────────────── gate + decision ───────────────────────────


@dataclass
class GateVerdict:
    verdict: str  # "keep" | "kill" | "unscored"
    score: float | None
    gate: float
    margin: float | None
    band: str | None
    reason: str


def gate_decision(score: float | None, gate: float = GATE) -> GateVerdict:
    """Kill/keep at the 0.65 gate. keep ⇔ score >= gate (inclusive, no off-by-one).

    Boundary pinned: 0.649 → kill(-0.001) · 0.650 → keep(+0.000) · 0.651 → keep(+0.001).
    """
    if score is None:
        return GateVerdict("unscored", None, gate, None, None,
                           "no score available (sidecar row or --score required)")
    margin = round(score - gate, 3)
    band = triage_band(score)
    if score >= gate:
        return GateVerdict("keep", score, gate, margin, band,
                           f"score {score} >= gate {gate}")
    return GateVerdict("kill", score, gate, margin, band,
                       f"score {score} < gate {gate}")


@dataclass
class KillDecision:
    verdict: str  # keep | kill | unscored
    score: float | None
    gate: float
    margin: float | None
    band: str | None
    trigger: str | None
    trigger_fired: bool
    fired: list[str]
    unresolvable: list[str]
    reasons: list[str]

    def to_payload(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "score": self.score,
            "gate": self.gate,
            "margin": self.margin,
            "band": self.band,
            "trigger": self.trigger,
            "trigger_fired": self.trigger_fired,
            "fired": self.fired,
            "unresolvable": self.unresolvable,
            "reasons": self.reasons,
        }


def evaluate_brief(
    *,
    score: float | None,
    trigger: str | None,
    ctx: EvalContext | None = None,
    gate: float = GATE,
) -> KillDecision:
    """Combined kill/keep decision: fired trigger ⇒ kill; else the gate decides."""
    base = gate_decision(score, gate)
    verdict, reasons = base.verdict, [base.reason]
    fired: list[str] = []
    unresolvable: list[str] = []
    trigger_fired = False
    if trigger is not None:
        if ctx is None:
            raise ValueError("trigger evaluation requires a pinned EvalContext (--as-of)")
        result = evaluate_trigger(trigger, ctx)
        fired = result.fired_names
        unresolvable = result.unresolvable
        trigger_fired = result.fired
        if result.fired:
            verdict = "kill"
            reasons = [f"kill-trigger fired: {', '.join(fired)}"] + reasons
        elif unresolvable:
            reasons = [f"{len(unresolvable)} predicate(s) unresolvable (never fire)"] + reasons
    return KillDecision(
        verdict=verdict,
        score=base.score,
        gate=base.gate,
        margin=base.margin,
        band=base.band,
        trigger=trigger,
        trigger_fired=trigger_fired,
        fired=fired,
        unresolvable=unresolvable,
        reasons=reasons,
    )


def kill_brief(
    decision: KillDecision,
    *,
    brief_path: str,
    brief_id: str | None,
    log_path: str | pathlib.Path,
    killed_by: str = "kill_eval",
    as_of: _dt.date | None = None,
) -> dict[str, Any]:
    """Append the single ``brief_killed`` row (log event + state flag only).

    Refuses to log a kill for a non-kill verdict. Moves nothing anywhere.
    """
    if decision.verdict != "kill":
        raise ValueError(f"refusing to log a kill for verdict={decision.verdict!r}")
    payload = decision.to_payload()
    payload.update(
        brief_id=brief_id,
        brief_path=brief_path,
        killed_by=killed_by,
        as_of=as_of.isoformat() if as_of else None,
    )
    return HopperLog(log_path).append(_KILL_EVENT, payload)


# ───────────────────────────── sidecar ─────────────────────────────


def load_sidecar(log_path: str | pathlib.Path) -> dict[str, dict[str, Any]]:
    """Latest score/trigger/state per ``brief_path`` from the hopper log."""
    state: dict[str, dict[str, Any]] = {}
    for row in HopperLog(log_path).rows():
        brief_path = row.get("brief_path")
        if not brief_path:
            continue
        entry = state.setdefault(brief_path, {})
        event = row.get("event")
        if event in ("brief_created", "scored", "rescored"):
            if row.get("initial_score") is not None:
                entry["score"] = float(row["initial_score"])
            elif row.get("score") is not None:
                entry["score"] = float(row["score"])
            if row.get("kill_trigger"):
                entry["kill_trigger"] = str(row["kill_trigger"])
            if row.get("brief_id"):
                entry["brief_id"] = str(row["brief_id"])
            entry["last_event"] = event
        elif event == _KILL_EVENT:
            entry["killed"] = True
            entry["last_event"] = event
    return state


def brief_paths(brief_dir: str | pathlib.Path = DEFAULT_BRIEF_DIR) -> list[pathlib.Path]:
    return sorted(pathlib.Path(brief_dir).glob("*-hypothesis.md"))


# ───────────────────────────── formatting ─────────────────────────────


def format_verdict(decision: KillDecision, brief_path: str | None = None) -> str:
    margin = "n/a" if decision.margin is None else f"{decision.margin:+.3f}"
    score_s = "n/a" if decision.score is None else f"{decision.score:.3f}"
    if decision.trigger is None:
        trig = "none"
    elif decision.trigger_fired:
        trig = "fired"
    elif decision.unresolvable:
        trig = f"unresolvable({len(decision.unresolvable)})"
    else:
        trig = "not_fired"
    parts = [
        f"VERDICT {decision.verdict}",
        f"margin={margin}",
        f"score={score_s}",
        f"gate={decision.gate:.2f}",
        f"band={decision.band or '-'}",
        f"trigger={trig}",
    ]
    if brief_path:
        parts.append(f"brief={brief_path}")
    return " ".join(parts)


# ──────────────────────────────── CLI ────────────────────────────────


def _parse_as_of(value: str) -> _dt.date:
    try:
        return _dt.date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"--as-of must be YYYY-MM-DD: {exc}") from exc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="kill_eval",
        description="Deterministic §5.3 kill-date evaluator + 0.65 gate boundary (G1b).",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_eval = sub.add_parser("eval", help="evaluate a trigger against a pinned context")
    p_eval.add_argument("--trigger", required=True)
    p_eval.add_argument("--as-of", dest="as_of", required=True, type=_parse_as_of)
    p_eval.add_argument("--context", help="JSON file: {today, metrics, labels, series, scores}")

    p_score = sub.add_parser("score", help="gate + trigger verdict for one brief")
    p_score.add_argument("--brief")
    p_score.add_argument("--score", type=float)
    p_score.add_argument("--trigger")
    p_score.add_argument(
        "--as-of", dest="as_of", type=_parse_as_of,
        help="required when the brief carries a sidecar kill_trigger (determinism)",
    )
    p_score.add_argument("--context")
    p_score.add_argument("--log", default=DEFAULT_LOG_PATH)

    p_intake = sub.add_parser("intake", help="read-only scan: per-brief verdicts for a brief dir")
    p_intake.add_argument("--dir", default=DEFAULT_BRIEF_DIR)
    p_intake.add_argument("--log", default=DEFAULT_LOG_PATH)
    p_intake.add_argument("--as-of", dest="as_of", required=True, type=_parse_as_of)

    p_kill = sub.add_parser("kill", help="evaluate + append brief_killed (log event + state flag only)")
    p_kill.add_argument("--brief", required=True)
    p_kill.add_argument("--score", type=float)
    p_kill.add_argument("--trigger")
    p_kill.add_argument("--as-of", dest="as_of", required=True, type=_parse_as_of)
    p_kill.add_argument("--log", default=DEFAULT_LOG_PATH)
    p_kill.add_argument("--dry-run", action="store_true")
    p_kill.add_argument("--killed-by", default="kill_eval:cli")

    p_list = sub.add_parser("list", help="latest state per brief from log + brief dir")
    p_list.add_argument("--dir", default=DEFAULT_BRIEF_DIR)
    p_list.add_argument("--log", default=DEFAULT_LOG_PATH)

    p_status = sub.add_parser("status", help="aggregate status counts")
    p_status.add_argument("--dir", default=DEFAULT_BRIEF_DIR)
    p_status.add_argument("--log", default=DEFAULT_LOG_PATH)
    return parser


def _context_for(args: argparse.Namespace) -> EvalContext:
    data: dict[str, Any] = {}
    if getattr(args, "context", None):
        data = json.loads(pathlib.Path(args.context).read_text(encoding="utf-8"))
    return context_from_mapping(data, as_of=getattr(args, "as_of", None))


def _cmd_eval(args: argparse.Namespace) -> int:
    ctx = _context_for(args)
    result = evaluate_trigger(args.trigger, ctx)
    for res in result.predicates:
        print(f"  PRED {res.status:<12} {res.expr} — {res.detail}")
    state = "fired" if result.fired else ("unresolvable" if result.unresolvable else "not_fired")
    print(f"TRIGGER {state} fired={result.fired} fired_names={result.fired_names}")
    return 0


def _decide(args: argparse.Namespace, sidecar: dict[str, dict[str, Any]]) -> tuple[KillDecision, str]:
    brief_path = getattr(args, "brief", None) or ""
    entry = sidecar.get(brief_path, {})
    score = args.score if args.score is not None else entry.get("score")
    trigger = args.trigger if getattr(args, "trigger", None) else entry.get("kill_trigger")
    ctx = _context_for(args) if trigger else None
    decision = evaluate_brief(score=score, trigger=trigger, ctx=ctx)
    return decision, brief_path


def _cmd_score(args: argparse.Namespace) -> int:
    sidecar = load_sidecar(args.log) if (args.brief and not args.score) else {}
    sidecar_trigger = sidecar.get(getattr(args, "brief", "") or "", {}).get("kill_trigger")
    if sidecar_trigger and not getattr(args, "trigger", None) and not args.as_of and not args.context:
        # LOW-1 (card 4bdde205 item 3): a sidecar-sourced trigger hits the
        # same determinism rule as an explicit --trigger (main() guards that
        # path only). Lint-style error, exit 2 — never the unhandled
        # ValueError traceback (rin live-repro).
        print(
            "LINT ERROR: --as-of is required when a trigger is evaluated "
            "(determinism): brief carries a sidecar kill_trigger but no "
            "pinned clock",
            file=sys.stderr,
        )
        return 2
    decision, brief_path = _decide(args, sidecar)
    print(format_verdict(decision, brief_path or None))
    for reason in decision.reasons:
        print(f"  reason: {reason}")
    return 0


def _cmd_intake(args: argparse.Namespace) -> int:
    """Read-only batch scan. A malformed trigger is cited as a ``lint_error``
    verdict for that brief and the batch CONTINUES (per-file failure semantics
    like ``scripts/hopper_lint.py``) — never a crash, never an aborted batch.
    """
    sidecar = load_sidecar(args.log)
    paths = brief_paths(args.dir)
    counts: dict[str, int] = {}
    for path in paths:
        key = str(path)
        entry = sidecar.get(key, {})
        score = entry.get("score")
        trigger = entry.get("kill_trigger")
        try:
            decision = evaluate_brief(
                score=score,
                trigger=trigger,
                ctx=EvalContext(today=args.as_of) if trigger else None,
            )
        except (KillTriggerLintError, BriefLintError) as exc:
            counts["lint_error"] = counts.get("lint_error", 0) + 1
            score_s = "n/a" if score is None else f"{score:.3f}"
            print(
                f"VERDICT lint_error margin=n/a score={score_s} gate={GATE:.2f} "
                f"band=- trigger=malformed brief={key}"
            )
            print(f"  lint: {exc}")
            continue
        counts[decision.verdict] = counts.get(decision.verdict, 0) + 1
        print(format_verdict(decision, key))
    print(
        f"INTAKE total={len(paths)} keep={counts.get('keep', 0)} "
        f"kill={counts.get('kill', 0)} unscored={counts.get('unscored', 0)} "
        f"lint={counts.get('lint_error', 0)}"
    )
    return 0


def _cmd_kill(args: argparse.Namespace) -> int:
    sidecar = load_sidecar(args.log)
    decision, brief_path = _decide(args, sidecar)
    print(format_verdict(decision, brief_path or None))
    if decision.verdict != "kill":
        print("  no brief_killed row written (verdict != kill)")
        return 0
    if args.dry_run:
        print("  dry-run: brief_killed row NOT written")
        return 0
    entry = sidecar.get(brief_path, {})
    row = kill_brief(
        decision,
        brief_path=brief_path,
        brief_id=entry.get("brief_id"),
        log_path=args.log,
        killed_by=args.killed_by,
        as_of=args.as_of,
    )
    print(f"  logged: {json.dumps(row, sort_keys=True)}")
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    sidecar = load_sidecar(args.log)
    paths = brief_paths(args.dir)
    for path in paths:
        entry = sidecar.get(str(path), {})
        state = "KILLED" if entry.get("killed") else "ACTIVE"
        score = entry.get("score")
        score_s = "n/a" if score is None else f"{score:.3f}"
        trig = "yes" if entry.get("kill_trigger") else "no"
        print(f"{path.name}  state={state} score={score_s} trigger={trig} last={entry.get('last_event', 'unlogged')}")
    print(f"LIST total={len(paths)} logged={sum(1 for p in paths if str(p) in sidecar)}")
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    sidecar = load_sidecar(args.log)
    paths = [str(p) for p in brief_paths(args.dir)]
    killed = sum(1 for p in paths if sidecar.get(p, {}).get("killed"))
    scored = sum(1 for p in paths if "score" in sidecar.get(p, {}))
    triggers = sum(1 for p in paths if "kill_trigger" in sidecar.get(p, {}))
    log_rows = len(HopperLog(args.log).rows())
    print(
        f"STATUS briefs={len(paths)} scored={scored} with_trigger={triggers} "
        f"killed={killed} active={len(paths) - killed} log_rows={log_rows} log={args.log}"
    )
    return 0


_HANDLERS = {
    "eval": _cmd_eval,
    "score": _cmd_score,
    "intake": _cmd_intake,
    "kill": _cmd_kill,
    "list": _cmd_list,
    "status": _cmd_status,
}


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.cmd == "score" and args.trigger and not args.as_of:
        parser.error("--as-of is required when a trigger is evaluated (determinism)")
    try:
        return _HANDLERS[args.cmd](args)
    except (KillTriggerLintError, BriefLintError) as exc:
        print(f"LINT ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
