"""B3 conversion ledger: all-attempts rows + mortality + v2 write-back (§9).

THE durable artifact (RSI2-7): one ``ayumi-conversion-ledger-row-v1`` record
per attempt — CONVERTED, NOT-CONVERTED (with per-clause detail), INERT (no
evaluation read), HALT — appended to
``data/rsi/conversions/conversion-ledger-<cycle_id>.jsonl`` (append-only,
atomic write + checksum sidecar). Nothing is dropped: ALL attempted
conversions are reported including failures — the mortality denominator
feeds RSI2-9 (``mortality_tally``).

Determinism (NFR-1): ``ledger_row_id`` is the sha256[:16] of the canonical
row body EXCLUDING the wall-clock header (``attempted_at_utc``) and the two
derived fields (``ledger_row_id``, ``conversion_ref``) — identical inputs
reproduce identical row ids and byte-identical bodies with the header
normalized.

Write-back bridge: every row (including HALT rows — a halt is information,
not silence) lands in findings-ledger v2 via ``ledger_v2.record_verdict``
with ``conversion_links=[ledger_row_id]`` — the field B2 reserved ("B3
fills"). The retest clock is preserved by ``ledger_v2`` as built (Q8).
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from rsi_v2 import artifacts as A
from rsi_v2 import ledger_v2

ROW_SCHEMA = "ayumi-conversion-ledger-row-v1"
VERDICTS = ("CONVERTED", "NOT-CONVERTED", "INERT", "HALT")
#: findings-ledger v2 verdict for a HALT ledger row (verdict HALTED).
HALT_V2_VERDICT = "HALTED"


def _canonical_body(row: dict[str, Any]) -> dict[str, Any]:
    """The row minus its wall-clock header and derived identity fields."""
    return {k: v for k, v in row.items()
            if k not in ("ledger_row_id", "conversion_ref", "attempted_at_utc")}


def row_id(body: dict[str, Any]) -> str:
    blob = json.dumps(body, sort_keys=True).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:16]


def build_row(*, cycle_id: str, run_id: str, code_commit: str,
              hypothesis: dict[str, Any], verdict: str,
              attempted_at_utc: str | None = None,
              stack_id: str | None = None, lock: dict[str, Any] | None = None,
              lock_path: Path | None = None, attempt: dict[str, Any] | None = None,
              failure_reason: str | None = None,
              stack_ref: str | None = None) -> dict[str, Any]:
    """One §9 ledger row for an attempt (or inert/halt event)."""
    if verdict not in VERDICTS:
        raise ValueError(f"verdict {verdict!r} not in {list(VERDICTS)}")
    payload = hypothesis["payload"]
    row = {
        "schema": ROW_SCHEMA,
        "cycle_id": cycle_id,
        "run_id": run_id,
        "code_commit": code_commit,
        "hypothesis_id": hypothesis["hypothesis_id"],
        "novelty_id": hypothesis["novelty_id"],
        "source_class": payload["source_class"],
        "stack_id": stack_id,
        "eligibility_lock": {
            "lock_ref": str(lock_path) if lock_path else None,
            "population_sha256": lock["population_sha256"] if lock else None,
            "verified": bool(lock),
        },
        "evaluation_partition": (attempt["evaluation_partition"] if attempt
                                 else (lock["evaluation_sources"] if lock else [])),
        "paired_comparison": attempt["paired_comparison"] if attempt else None,
        "clauses": attempt["clauses"] if attempt else None,
        "verdict": verdict,
        "failure_reason": failure_reason,
        "before_after_artifact_refs": [ref for ref in (stack_ref,
                                                       str(lock_path) if lock_path else None)
                                       if ref],
    }
    rid = row_id(_canonical_body(row))
    row["ledger_row_id"] = rid
    row["conversion_ref"] = f"conv-{rid[:12]}"
    if attempted_at_utc is not None:
        row["attempted_at_utc"] = attempted_at_utc
    else:
        row["attempted_at_utc"] = datetime.now(timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ")
    return row


def append_row(path: Path, row: dict[str, Any]) -> str:
    """Append ONE row (atomic rewrite + checksum sidecar); returns the sha."""
    path = Path(path)
    existing = path.read_bytes() if path.exists() else b""
    if existing and not existing.endswith(b"\n"):
        existing += b"\n"
    line = (json.dumps(row, sort_keys=True) + "\n").encode("utf-8")
    A.write_atomic(path, existing + line)
    return A.write_checksum_sidecar(path)


def read_rows(path: Path) -> list[dict[str, Any]]:
    path = Path(path)
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        if rec.get("schema") != ROW_SCHEMA:
            raise ValueError(f"conversion ledger at {path} carries foreign "
                             f"schema {rec.get('schema')!r} — refusing")
        rows.append(rec)
    return rows


# ---------------------------------------------------------------------------
# mortality (RSI2-9 denominators; B5 consumes these refs)
# ---------------------------------------------------------------------------
def mortality_tally(rows: list[dict[str, Any]]) -> dict[str, Any]:
    attempts = len(rows)
    converted = sum(1 for r in rows if r["verdict"] == "CONVERTED")
    not_converted = sum(1 for r in rows if r["verdict"] == "NOT-CONVERTED")
    inert = sum(1 for r in rows if r["verdict"] == "INERT")
    halted = sum(1 for r in rows if r["verdict"] == "HALT")
    histogram: dict[str, int] = {}
    for r in rows:
        for clause, verdict in sorted((r.get("clauses") or {}).items()):
            if verdict == "FAIL":
                histogram[clause] = histogram.get(clause, 0) + 1
    mortality = round(1.0 - converted / attempts, 6) if attempts else None
    return {
        "attempts": attempts,
        "converted": converted,
        "not_converted": not_converted,
        "inert": inert,
        "halted": halted,
        "mortality": mortality,
        "clause_failure_histogram": dict(sorted(histogram.items())),
    }


# ---------------------------------------------------------------------------
# findings-ledger v2 write-back bridge (RSI2-6; conversion_links = "B3 fills")
# ---------------------------------------------------------------------------
def write_back(row: dict[str, Any], hypothesis: dict[str, Any], *,
               store_path: Path, v1_path: Path | None = None,
               now: datetime | None = None) -> dict[str, Any]:
    """Record the verdict in findings-ledger v2 with ``conversion_links``.

    HALT rows also write back (verdict ``HALTED``). The retest clock is
    preserved verbatim by ``ledger_v2`` (Q8 ruling).
    """
    verdict_v2 = HALT_V2_VERDICT if row["verdict"] == "HALT" else row["verdict"]
    return ledger_v2.record_verdict(
        hypothesis["hypothesis_id"], verdict_v2,
        list(row["before_after_artifact_refs"]),
        store_path=Path(store_path),
        source_class=row["source_class"],
        novelty_id=row["novelty_id"],
        partition_record_ref=hypothesis["partition_sha256"],
        conversion_links=[row["ledger_row_id"]],
        v1_path=Path(v1_path) if v1_path else None,
        now=now)
