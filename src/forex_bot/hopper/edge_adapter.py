"""Edge-format brief adapter + scoring-gate wiring (G-batch 1a, card 1598cd8b).

Canonical brief unit per review memo F1
(``docs/audits/ayumi-hopper-design-review-2026-11.md``): the Edge Hypothesis
markdown tracked in ``docs/edges/`` plus a structured sidecar row in the
brief-lifecycle log ``data/research/hopper_log.jsonl`` (brief_id / score /
lane / author / kill_trigger keyed by ``brief_path`` — exactly what the
wave-1 intake already wrote).

``parse_edge_brief()`` feeds the existing :class:`~forex_bot.hopper.brief_schema.Brief`
dataclass *leniently*: it extracts what the Edge markdown + sidecar row
actually carry and raises only on structurally broken input. The shipped
§5.1 lint (``lint_brief``) stays strict and is reachable only behind the
opt-in ``lint=True`` flag, for generator-emitted briefs (design §5.1 as
amended by memo F1).

Gate wiring (memo §4 G1a item 2):
    adapter -> score_brief -> triage_band -> one "scored" JSONL row
Every adapter action appends exactly one row to the lifecycle log (path
pinned as the :class:`~forex_bot.hopper.log.HopperLog` default — memo F2).
``calibration_mode`` defaults ON: the auto-promote band is downgraded to
``human_gate`` and ``promoted`` is always ``False`` (roadmap W1 gate: zero
auto-promotion).

Re-score + kill-list helpers read their targets from the sidecar rows
(memo §4 G1a item 3). The deterministic §5.3 kill-date evaluator belongs
to G1b (card e5b835e2) and intentionally does not live here.
"""

from __future__ import annotations

import datetime as _dt
import json
import pathlib
import re
from typing import Any

from forex_bot.hopper.brief_schema import (
    Brief,
    BriefLintError,  # noqa: F401  (re-exported for facade convenience)
    lint_brief,
    split_sections,
)
from forex_bot.hopper.log import HopperLog
from forex_bot.hopper.scorer import ScoreBreakdown, score_brief

#: Canonical brief-lifecycle log (memo F2 pin; HopperLog's own default).
HOPPER_LOG_PATH = "data/research/hopper_log.jsonl"

#: Where canonical Edge briefs live (relative to the repo root).
EDGES_DIR = pathlib.Path("docs/edges")

_BRIEF_SUFFIX = "-hypothesis.md"

_FENCE_RE = re.compile(r"```(?:json)?\s*\n(.*?)```", re.DOTALL)
_TRIGGER_RE = re.compile(r"`(trigger:[^`]*)`")


class EdgeParseError(ValueError):
    """Raised when a file is not a recognisable Edge Hypothesis brief."""


def brief_slug(path: str | pathlib.Path) -> str:
    """``docs/edges/foo-hypothesis.md`` -> ``foo``."""
    name = pathlib.Path(path).name
    if name.endswith(_BRIEF_SUFFIX):
        name = name[: -len(_BRIEF_SUFFIX)]
    return name.removesuffix(".md")


def load_sidecar_rows(log_path: str | pathlib.Path | None = None) -> dict[str, dict[str, Any]]:
    """Index ``brief_created`` sidecar rows by ``brief_path`` (last wins)."""
    log = HopperLog(log_path) if log_path is not None else HopperLog()
    index: dict[str, dict[str, Any]] = {}
    for row in log.rows():
        if row.get("event") == "brief_created" and row.get("brief_path"):
            index[str(row["brief_path"])] = row
    return index


def match_sidecar(
    sidecar_rows: dict[str, dict[str, Any]] | None,
    path: str | pathlib.Path,
) -> dict[str, Any] | None:
    """Find the sidecar row for *path*; tolerant of relative/absolute forms.

    Matching order: exact ``brief_path`` key, then same file name, then
    suffix match. Returns ``None`` when *sidecar_rows* is empty/None or no
    row matches (pre-wave-1 briefs have no sidecar row — that is normal).
    """
    if not sidecar_rows:
        return None
    p = pathlib.Path(path)
    keys = (
        str(p),
        p.as_posix(),
        str(p.resolve()),
        p.name,
    )
    for key in keys:
        if key in sidecar_rows:
            return sidecar_rows[key]
    for key, row in sidecar_rows.items():
        if key.endswith(p.name) or pathlib.Path(key).name == p.name:
            return row
    return None


def _extract_score_stub(text: str) -> dict[str, Any]:
    """Return the first fenced JSON block that looks like a SCORE STUB.

    Lenient by design: unparsable or non-stub blocks are skipped, missing
    stub yields ``{}`` (real pre-wave-1 briefs have none).
    """
    for m in _FENCE_RE.finditer(text):
        try:
            block = json.loads(m.group(1))
        except json.JSONDecodeError:
            continue
        if isinstance(block, dict) and (
            "brief" in block or "generated_at" in block or "initial_score" in block
        ):
            return block
    return {}


def _extract_trigger(text: str) -> str:
    """First inline-code ``trigger:`` expression in the brief (or empty)."""
    m = _TRIGGER_RE.search(text)
    return m.group(1).strip() if m else ""


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def parse_edge_brief(
    text: str,
    name: str = "brief.md",
    *,
    sidecar: dict[str, Any] | None = None,
    lint: bool = False,
) -> Brief:
    """Parse Edge Hypothesis markdown (+ optional sidecar row) into a Brief.

    Lenient contract: real intake briefs parse with zero schema errors
    (memo §4 AC1). Only structurally broken input (empty text or no
    ``#``-level Hypothesis heading) raises :class:`EdgeParseError`.
    ``##`` sections are captured when present but are optional — several
    canonical briefs (wave-5 family briefs) are top-level bullet lists.

    The body passes through verbatim: no format rewriting. Dimensions of
    the shipped rubric read Edge briefs as they are — since card 4bdde205
    the shipped rubric counts numbered enumerations as list steps too
    (previously they scored as prose; placement deltas are recorded
    honestly by the gate-wiring tests either way, never normalized away
    in the adapter).

    ``lint=True`` opts into the strict shipped §5.1 lint
    (:func:`~forex_bot.hopper.brief_schema.lint_brief`) for generator-emitted
    briefs; it raises :class:`~forex_bot.hopper.brief_schema.BriefLintError`
    and ignores the sidecar overlay (§5.1 briefs are self-contained).
    """
    if lint:
        return lint_brief(text, name=name)

    if not text.strip():
        raise EdgeParseError(f"{name}: empty brief")
    headings = [ln for ln in text.splitlines() if ln.startswith("# ")]
    if not any("hypothesis" in h.lower() for h in headings):
        raise EdgeParseError(f"{name}: no Edge Hypothesis heading")
    sections = split_sections(text)

    row = sidecar or {}
    stub = _extract_score_stub(text)
    slug = brief_slug(name)

    brief_id = str(row.get("brief_id") or stub.get("brief") or slug)
    score = row.get("initial_score", stub.get("initial_score", 0.0))
    kill_trigger = str(row.get("kill_trigger") or _extract_trigger(text) or "")

    brief = Brief(
        name=brief_id,
        uuid=str(row.get("uuid") or brief_id),
        source_generator=str(row.get("source_generator") or "edge-intake"),
        generated_at=str(stub.get("generated_at") or row.get("ts") or ""),
        kill_trigger=kill_trigger,
        initial_score=_as_float(score),
        body=text,
        sections=sections,
        author=str(row.get("author") or ""),
        lane=str(row.get("lane") or ""),
        brief_path=str(row.get("brief_path") or ""),
        sidecar=dict(row),
    )
    return brief


def parse_edge_brief_file(
    path: str | pathlib.Path,
    *,
    sidecar_rows: dict[str, dict[str, Any]] | None = None,
    log: HopperLog | None = None,
    lint: bool = False,
) -> Brief:
    """Read *path*, apply the matching sidecar row, and return a Brief.

    ``sidecar_rows=None`` auto-loads from the pinned lifecycle log;
    pass ``{}`` (or an explicit index) to control the source. When *log*
    is given, this parse action appends exactly one ``brief_parsed`` row
    (AC3: one JSONL row per adapter action).
    """
    p = pathlib.Path(path)
    text = p.read_text(encoding="utf-8")
    if sidecar_rows is None:
        sidecar_rows = load_sidecar_rows()
    row = match_sidecar(sidecar_rows, p)
    brief = parse_edge_brief(text, name=p.name, sidecar=row, lint=lint)
    if not brief.brief_path:
        brief.brief_path = p.as_posix()
    if log is not None:
        log.append(
            "brief_parsed",
            {
                "brief_id": brief.name,
                "brief_uuid": brief.uuid,
                "brief_path": brief.brief_path,
                "lane": brief.lane,
                "author": brief.author,
                "initial_score": brief.initial_score,
                "has_sidecar": bool(row),
                "source": "edge_adapter",
                "lint": bool(lint),
            },
        )
    return brief


def score_edge_brief(
    brief: Brief,
    *,
    log: HopperLog | None = None,
    now: _dt.datetime | None = None,
    correlation: float | None = None,
    calibration_mode: bool = True,
    event: str = "scored",
) -> ScoreBreakdown:
    """Wire a parsed Brief through score_brief -> triage_band -> log row.

    Appends exactly one *event* row (``"scored"`` or ``"rescored"``) when
    *log* is given. ``calibration_mode`` defaults ON and the returned
    breakdown never promotes in that mode (``promoted`` is False; an
    auto_promote-band total is downgraded to ``human_gate``).
    """
    breakdown = score_brief(
        brief,
        now=now,
        correlation=correlation,
        calibration_mode=calibration_mode,
    )
    if log is not None:
        payload = breakdown.as_dict()
        payload.update(
            {
                "brief_id": brief.name,
                "brief_uuid": brief.uuid,
                "brief_path": brief.brief_path or None,
                "lane": brief.lane,
                "author": brief.author,
                "source_generator": brief.source_generator,
                "source": "edge_adapter",
            }
        )
        log.append(event, payload)
    return breakdown


def kill_list(sidecar_rows: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Kill triggers + identity from sidecar rows (G1a item 3; display only).

    Evaluation of the §5.3 boolean grammar is G1b (kill_eval) and is
    deliberately not attempted here.
    """
    out: list[dict[str, Any]] = []
    for row in sidecar_rows.values():
        if row.get("event") != "brief_created":
            continue
        out.append(
            {
                "brief_id": row.get("brief_id") or brief_slug(row.get("brief_path", "")),
                "brief_path": row.get("brief_path"),
                "kill_trigger": row.get("kill_trigger") or "",
                "lane": row.get("lane") or "",
                "author": row.get("author") or "",
                "initial_score": row.get("initial_score"),
                "lifecycle": row.get("lifecycle") or "",
            }
        )
    out.sort(key=lambda entry: str(entry["brief_id"]))
    return out


def rescore_from_sidecar(
    sidecar_rows: dict[str, dict[str, Any]],
    *,
    log: HopperLog | None = None,
    edges_dir: str | pathlib.Path = EDGES_DIR,
    now: _dt.datetime | None = None,
    calibration_mode: bool = True,
) -> list[tuple[Brief, ScoreBreakdown]]:
    """Re-score every brief named by a sidecar row (event ``rescored``).

    Each brief costs exactly one ``brief_parsed`` row + one ``rescored``
    row when *log* is given. Briefs whose file is missing are skipped
    (reported by the caller) — never silently re-scored against stale text.
    """
    results: list[tuple[Brief, ScoreBreakdown]] = []
    for row in sidecar_rows.values():
        if row.get("event") != "brief_created":
            continue
        raw = pathlib.Path(str(row.get("brief_path") or ""))
        path = raw if raw.is_file() else pathlib.Path(edges_dir) / raw.name
        if not path.is_file():
            continue
        brief = parse_edge_brief_file(path, sidecar_rows=sidecar_rows, log=log)
        breakdown = score_edge_brief(
            brief,
            log=log,
            now=now,
            calibration_mode=calibration_mode,
            event="rescored",
        )
        results.append((brief, breakdown))
    return results
