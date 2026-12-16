"""Brief schema — parse and lint hopper hypothesis briefs.

Implements §5.1 of ``docs/roadmaps/strategy-factory/rd-hopper-engine-design.md``.
A brief is a markdown file with required header fields and required sections.
The kill-date MUST be an explicit boolean ``trigger:`` expression (§5.3);
prose kill-dates fail the lint (``hopper_lint`` enforces this at write time).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

REQUIRED_HEADER_FIELDS = (
    "UUID",
    "Source generator",
    "Generated at",
    "Kill-date trigger",
    "Initial score",
)

REQUIRED_SECTIONS = (
    "HYPOTHESIS",
    "MECHANISM",
    "TIMEFRAME ARBITRAGE",
    "EVIDENCE OUTSIDE BACKTEST",
    "ALTERNATIVE EXPLANATIONS",
    "KILL CRITERIA",
    "RAW-MATERIAL PROVENANCE",
    "PROPOSED TUNING / VARIANT",
    "SUGGESTED OWNER LANE",
    "INITIAL CONTAINMENT",
)

# Boolean kill-date trigger grammar (§5.3). Examples that must pass:
#   trigger: date >= 2027-01-01
#   trigger: forward_test_trade_count >= 50
#   trigger: regime_distribution.trending >= 0.60 OR date >= 2025-12-31
#   trigger: hopper_score_below(0.40, count=2) OR date >= 2026-12-31
_TRIGGER_RE = re.compile(
    r"^\s*trigger:\s*\S.*$",
    re.MULTILINE,
)

_GENERATORS = {f"G{i}" for i in range(1, 8)}
_OWNER_LANES = {"strategy", "infra", "ml", "research"}


class BriefLintError(ValueError):
    """Raised when a brief violates the schema / kill-date grammar."""

    def __init__(self, errors: list[str]) -> None:
        self.errors = errors
        super().__init__("brief lint failed: " + "; ".join(errors))


@dataclass
class Brief:
    """A parsed hopper brief.

    The trailing optional fields carry Edge-format adapter metadata
    (card 1598cd8b, G-batch 1a): they default empty so every shipped
    ``parse_brief``/``lint_brief`` construction site is unaffected.
    """

    name: str
    uuid: str
    source_generator: str
    generated_at: str
    kill_trigger: str
    initial_score: float
    body: str
    sections: dict[str, str] = field(default_factory=dict)
    # Edge-adapter extensions (sidecar overlay; see edge_adapter.py).
    author: str = ""
    lane: str = ""
    brief_path: str = ""
    sidecar: dict = field(default_factory=dict)


def _split_header_fields(text: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    for line in text.splitlines():
        m = re.match(r"^\*\*(.+?):\*\*\s*(.*)$", line.strip())
        if m:
            fields[m.group(1).strip()] = m.group(2).strip()
    return fields


def _split_sections(text: str) -> dict[str, str]:
    sections: dict[str, str] = {}
    current: str | None = None
    buf: list[str] = []
    for line in text.splitlines():
        m = re.match(r"^##\s+(.+?)\s*$", line)
        if m:
            if current is not None:
                sections[current] = "\n".join(buf).strip()
            current = m.group(1).strip()
            buf = []
        elif current is not None:
            buf.append(line)
    if current is not None:
        sections[current] = "\n".join(buf).strip()
    return sections


def parse_brief(text: str, name: str = "brief.md") -> Brief:
    """Parse brief text into a :class:`Brief`. Raises BriefLintError on schema violations."""
    fields = _split_header_fields(text)
    errors: list[str] = []

    for req in REQUIRED_HEADER_FIELDS:
        if req not in fields or not fields[req]:
            errors.append(f"missing header field: {req}")

    sections = _split_sections(text)
    for req in REQUIRED_SECTIONS:
        key = next((s for s in sections if s.upper() == req), None)
        if key is None:
            errors.append(f"missing section: {req}")
        elif not sections[key]:
            errors.append(f"empty section: {req}")

    if errors:
        raise BriefLintError(errors)

    gen = fields["Source generator"]
    if gen not in _GENERATORS:
        errors.append(f"unknown source generator: {gen} (expected G1..G7)")
    try:
        score = float(fields["Initial score"])
    except ValueError:
        errors.append(f"initial score not a float: {fields['Initial score']}")
        score = -1.0
    else:
        if not 0.0 <= score <= 1.0:
            errors.append(f"initial score out of range [0,1]: {score}")
    lane = sections.get("SUGGESTED OWNER LANE", "").strip().lower()
    if lane not in _OWNER_LANES:
        errors.append(f"invalid suggested owner lane: {lane!r} (expected one of {sorted(_OWNER_LANES)})")
    if "does not touch production" not in sections.get("INITIAL CONTAINMENT", "").lower():
        errors.append("INITIAL CONTAINMENT must state it does NOT touch production")

    if errors:
        raise BriefLintError(errors)

    return Brief(
        name=name,
        uuid=fields["UUID"],
        source_generator=gen,
        generated_at=fields["Generated at"],
        kill_trigger=fields["Kill-date trigger"],
        initial_score=score,
        body=text,
        sections=sections,
    )


def lint_kill_trigger(trigger: str) -> list[str]:
    """Validate the boolean kill-date trigger grammar (§5.3). Returns error list."""
    errors: list[str] = []
    if not _TRIGGER_RE.search(trigger):
        errors.append("kill-date trigger must contain an explicit 'trigger:' boolean expression")
        return errors
    expr = trigger.split("trigger:", 1)[1].strip()
    if not expr:
        errors.append("empty trigger expression")
    # Reject prose: a valid trigger only contains identifiers, numbers, dates,
    # comparison/logic operators, parentheses and commas.
    residue = re.sub(
        r"[A-Za-z_][A-Za-z0-9_.]*|[0-9]{4}-[0-9]{2}-[0-9]{2}|\d+(?:\.\d+)?"
        r"|>=|<=|==|!=|>|<|=|\(|\)|,|AND|OR|NOT|\s",
        "",
        expr,
    )
    if residue:
        errors.append(f"trigger contains non-boolean prose: {residue!r}")
    return errors


def lint_brief(text: str, name: str = "brief.md") -> Brief:
    """Parse + full lint, including the kill-date boolean grammar."""
    brief = parse_brief(text, name=name)
    errors = lint_kill_trigger(brief.kill_trigger)
    if errors:
        raise BriefLintError(errors)
    return brief


def split_header_fields(text: str) -> dict[str, str]:
    """Public ``**Field:`` header splitter (Edge adapter reuses the grammar)."""
    return _split_header_fields(text)


# --- Hypothesis-batch manifest (card 62a42987) -----------------------------

MIN_HYPOTHESES_PER_BATCH = 10
"""A hypothesis batch must carry at least this many rows (card 62a42987)."""

BATCH_SCHEMA = "hypothesis_batch"
BATCH_VERSION = 1

_BATCH_TOP_KEYS = ("schema", "version", "rows")
_BATCH_ROW_KEYS = ("id", "statement", "source_ref", "readout")


def _first_bad_field(batch: object) -> str | None:
    """Return the message naming the FIRST bad field, or None if valid.

    Field order: top-level ``schema``, ``version``, ``rows`` (exact key set,
    types, values), then each row in order and each of its keys (exact key
    set, non-empty strings).
    """
    if not isinstance(batch, dict):
        return f"batch: not a dict (got {type(batch).__name__})"

    schema = batch.get("schema")
    if "schema" not in batch:
        return "schema: missing"
    if schema != BATCH_SCHEMA:
        return f"schema: must equal {BATCH_SCHEMA!r} (got {schema!r})"

    if "version" not in batch:
        return "version: missing"
    if batch["version"] != BATCH_VERSION:
        return f"version: must equal {BATCH_VERSION} (got {batch['version']!r})"

    if "rows" not in batch:
        return "rows: missing"
    rows = batch["rows"]
    if not isinstance(rows, list):
        return f"rows: must be a list (got {type(rows).__name__})"
    if len(rows) < MIN_HYPOTHESES_PER_BATCH:
        return (
            f"rows: batch carries {len(rows)} hypotheses,"
            f" below the minimum {MIN_HYPOTHESES_PER_BATCH}"
        )

    extras = sorted(set(batch) - set(_BATCH_TOP_KEYS))
    if extras:
        return f"{extras[0]}: unknown extra top-level key"

    for i, row in enumerate(rows):
        if not isinstance(row, dict):
            return f"rows[{i}]: not a dict (got {type(row).__name__})"
        for key in _BATCH_ROW_KEYS:
            if key not in row:
                return f"rows[{i}].{key}: missing"
            value = row[key]
            if not isinstance(value, str) or not value.strip():
                return f"rows[{i}].{key}: must be a non-empty string"
        row_extras = sorted(set(row) - set(_BATCH_ROW_KEYS))
        if row_extras:
            return f"rows[{i}].{row_extras[0]}: unknown extra row key"
    return None


def validate_hypothesis_batch(batch: object) -> None:
    """Validate a hypothesis-batch manifest; raise BriefLintError naming the
    first bad field (card 62a42987).

    A batch is a dict with exactly the top-level keys ``schema``
    (== "hypothesis_batch"), ``version`` (== 1) and ``rows`` (a list of at
    least MIN_HYPOTHESES_PER_BATCH rows); each row is a dict with exactly the
    keys ``id``, ``statement``, ``source_ref``, ``readout``, all non-empty
    strings. An unknown extra key is a bad field too.
    """
    msg = _first_bad_field(batch)
    if msg is not None:
        raise BriefLintError([msg])


def split_sections(text: str) -> dict[str, str]:
    """Public ``## Section`` splitter (Edge adapter reuses the grammar)."""
    return _split_sections(text)
