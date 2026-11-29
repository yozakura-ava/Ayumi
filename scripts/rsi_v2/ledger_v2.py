"""Findings-ledger v2: additive records + verdict write-back (B2-3, §8; Q8).

RSI2-6: verdicts write back to a findings-ledger v2 schema carrying exactly:
source class, novelty id, partition record ref, conversion links (B3 fills),
quarantine refs.

Q8 ruling (card cbb10b9a): findings-ledger v1 lives at
``data/rsi/findings-ledger.json`` (Ava-owned, 26 findings). This module is
ADDITIVE ONLY over v1:

* the v1 file is READ-ONLY here (its schema is Ava-owned — this module never
  writes it, and reads it only optionally + defensively to PRESERVE the
  retest clock);
* v2 records append to ``data/rsi/findings-ledger-v2.jsonl`` (atomic +
  sidecar);
* the retest clock is NEVER reset: a verdict for a tuple whose earlier v2
  verdict (or a matching v1 finding) carried a clock copies it VERBATIM; a
  genuinely new tuple starts with ``retest_clock_source: "new"``.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from rsi_v2 import artifacts as A

LEDGER_V2_SCHEMA = "ayumi-findings-ledger-v2-record-v1"
#: RSI2-6-listed fields every v2 record MUST carry.
REQUIRED_V2_FIELDS = ("source_class", "novelty_id", "partition_record_ref",
                      "conversion_links", "quarantine_refs")
#: the default v1 location (Q8 ruling — supplied at dispatch).
V1_DEFAULT_PATH = "data/rsi/findings-ledger.json"


class LedgerError(RuntimeError):
    """Loud ledger violation."""


def _now(now: datetime | None) -> str:
    return (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _load_v1(path: Path) -> list[dict[str, Any]]:
    """Defensively read the Ava-owned v1 findings ledger (never written).

    Accepts a top-level list or {"findings": [...]}; records are opaque —
    the only fields this module touches are optional novelty/tuple/clock
    markers used to PRESERVE a retest clock. Any parse failure is loud
    (fail-loud over silent assumption), but a missing file is not an error
    (v1 predates v2; the clock source is then "new").
    """
    path = Path(path)
    if not path.exists():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise LedgerError(f"findings-ledger v1 at {path} is not valid JSON: "
                          f"{exc} — refusing to guess at an Ava-owned file") from exc
    if isinstance(payload, dict):
        payload = payload.get("findings", [])
    if not isinstance(payload, list):
        raise LedgerError(f"findings-ledger v1 at {path} is not a findings list")
    return payload


def _v1_clock(v1_records: list[dict[str, Any]],
              novelty_id: str) -> dict[str, Any] | None:
    """Find a v1 retest clock for this tuple (field names are Ava's; the
    recognized markers are a 'novelty_id' match + any of
    retest_clock/next_retest/retest_due)."""
    for rec in v1_records:
        if not isinstance(rec, dict):
            continue
        if rec.get("novelty_id") != novelty_id:
            continue
        for field in ("retest_clock", "next_retest", "retest_due"):
            if field in rec:
                return {"value": rec[field], "field": field, "source": "v1"}
    return None


def record_verdict(hypothesis_id: str, verdict: str, artifact_refs: list[str],
                   *, store_path: Path, source_class: str,
                   novelty_id: str, partition_record_ref: str,
                   conversion_links: list[str] | None = None,
                   quarantine_refs: list[str] | None = None,
                   v1_path: Path | None = None,
                   now: datetime | None = None) -> dict[str, Any]:
    """Append ONE findings-ledger v2 verdict record (additive, atomic).

    Retest-clock discipline: the clock of the FIRST verdict for this
    hypothesis (or its v1 predecessor) is preserved verbatim on every later
    verdict — never reset by a re-verdict.
    """
    if not verdict or not isinstance(verdict, str):
        raise LedgerError("verdict must be a non-empty string")
    store_path = Path(store_path)
    existing = _read_jsonl(store_path)
    prior_clock = None
    for rec in existing:
        if rec.get("hypothesis_id") == hypothesis_id:
            prior_clock = {"value": rec.get("retest_clock"),
                           "source": rec.get("retest_clock_source")}
            break
    clock_source = "preserved"
    if prior_clock is None:
        v1 = _load_v1(Path(v1_path)) if v1_path else []
        found = _v1_clock(v1, novelty_id) if v1 else None
        if found:
            prior_clock = {"value": found["value"], "source": "v1"}
            clock_source = "v1"
        else:
            prior_clock = {"value": None, "source": "new"}
            clock_source = "new"
    record = {
        "schema": LEDGER_V2_SCHEMA,
        "hypothesis_id": hypothesis_id,
        "verdict": verdict,
        "verdict_at_utc": _now(now),
        "source_class": source_class,
        "novelty_id": novelty_id,
        "partition_record_ref": partition_record_ref,
        "conversion_links": list(conversion_links or []),
        "quarantine_refs": list(quarantine_refs or []),
        "artifact_refs": list(artifact_refs or []),
        "retest_clock": prior_clock["value"],
        "retest_clock_source": clock_source,
    }
    for field in REQUIRED_V2_FIELDS:
        if field not in record:
            raise LedgerError(f"v2 record missing required field {field!r}")
    blob = store_path.read_bytes() if store_path.exists() else b""
    A.write_atomic(store_path, blob + (json.dumps(record, sort_keys=True)
                                       + "\n").encode("utf-8"))
    A.write_checksum_sidecar(store_path)
    return record


def read_ledger(store_path: Path) -> list[dict[str, Any]]:
    return _read_jsonl(Path(store_path))


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rec = json.loads(line)
            if rec.get("schema") != LEDGER_V2_SCHEMA:
                raise LedgerError(
                    f"findings-ledger v2 at {path} carries foreign record "
                    f"schema {rec.get('schema')!r} — refusing")
            out.append(rec)
    return out
