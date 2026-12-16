"""Hypothesis-batch intake (card 62a42987).

Converts findings-ledger rows into validated hypothesis batches and writes
them to an output directory given as a REQUIRED argument. The live queue is
``data/hopper-queue`` under the repo root; it is only touched when that exact
path is passed as ``output_dir`` — the module has no default queue path, no
import-time side effect and reads nothing at import.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from forex_bot.hopper.brief_schema import (
    BATCH_SCHEMA,
    BATCH_VERSION,
    MIN_HYPOTHESES_PER_BATCH,
    BriefLintError,
    validate_hypothesis_batch,
)

_MAX_ROWS_PER_BATCH = 25
"""Upper bound on one written batch; batches are balanced so every batch
still carries at least MIN_HYPOTHESES_PER_BATCH rows."""


def usable_ledger_row(row: Any) -> bool:
    """A usable hypothesis: non-empty id and statement plus a retest_trigger
    (the preregistered readout) as a non-empty string or non-empty list."""
    if not isinstance(row, dict):
        return False
    fid = row.get("finding_id")
    stmt = row.get("statement")
    trig = row.get("retest_trigger")
    if not (isinstance(fid, str) and fid.strip()):
        return False
    if not (isinstance(stmt, str) and stmt.strip()):
        return False
    if isinstance(trig, list):
        return bool(trig)
    return bool(isinstance(trig, str) and trig.strip())


def ledger_row_to_batch_row(row: dict, source_name: str = "findings-ledger.json") -> dict:
    """Map one ledger finding to a batch row (see the intake note)."""
    trig = row["retest_trigger"]
    readout = "; ".join(str(t) for t in trig) if isinstance(trig, list) else trig
    fid = row["finding_id"].strip()
    return {
        "id": fid,
        "statement": row["statement"].strip(),
        "source_ref": f"{source_name}#{fid}",
        "readout": readout.strip(),
    }


def _balanced_sizes(n_rows: int) -> list[int]:
    """Split n_rows into batch sizes <= _MAX_ROWS_PER_BATCH, all >= the
    minimum whenever n_rows >= MIN_HYPOTHESES_PER_BATCH (balanced split)."""
    n_batches = max(1, -(-n_rows // _MAX_ROWS_PER_BATCH))
    base, extra = divmod(n_rows, n_batches)
    return [base + (1 if i < extra else 0) for i in range(n_batches)]


def convert_rows(rows: list[dict], output_dir: Path) -> list[Path]:
    """Convert usable batch rows into validated batches written under
    ``output_dir`` (a required argument with no default). Returns the
    written file paths. Raises BriefLintError if fewer usable rows than
    MIN_HYPOTHESES_PER_BATCH, or if any built batch fails validation."""
    if not isinstance(output_dir, Path):
        output_dir = Path(output_dir)
    usable = [ledger_row_to_batch_row(r) for r in rows if usable_ledger_row(r)]
    if len(usable) < MIN_HYPOTHESES_PER_BATCH:
        raise BriefLintError(
            [
                f"rows: only {len(usable)} usable hypothesis rows,"
                f" below the minimum {MIN_HYPOTHESES_PER_BATCH}"
            ]
        )

    batch_rows: list[list[dict]] = []
    pos = 0
    for size in _balanced_sizes(len(usable)):
        batch_rows.append(usable[pos : pos + size])
        pos += size

    output_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for i, rows_chunk in enumerate(batch_rows, start=1):
        batch = {"schema": BATCH_SCHEMA, "version": BATCH_VERSION, "rows": rows_chunk}
        validate_hypothesis_batch(batch)
        path = output_dir / f"hypothesis-batch-{i:02d}.json"
        path.write_text(json.dumps(batch, indent=2, sort_keys=False) + "\n")
        written.append(path)
    return written


def convert_ledger(source_path: Path, output_dir: Path) -> list[Path]:
    """Convert a findings ledger (top-level ``findings`` key) into validated
    hypothesis batches written under ``output_dir``. The source is opened
    read-only; nothing outside ``output_dir`` is written."""
    if not isinstance(source_path, Path):
        source_path = Path(source_path)
    with source_path.open("r", encoding="utf-8") as fh:
        ledger = json.load(fh)
    rows = ledger.get("findings", []) if isinstance(ledger, dict) else []
    return convert_rows(rows, output_dir)
