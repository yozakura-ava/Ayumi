"""AME JournalBus — append-only JSONL journals with mandatory attribution.

Slice C (card 279bb0e1-6413-4d96-a4d7-3de530197b4f). REQ AME-7: every order,
rejection, and decision journal row carries strategy id, symbol, timeframe,
timestamp, reason (S3 — 100% coverage, automated check over the journal
files). REQ AME-15: reconciliation mismatches journal P0 here. NFR-4: the
journals are append-only JSONL, schema-versioned; no rewrite of history,
ever.

Files (golden spec §6 Data): <log-dir>/<account>/decisions.jsonl,
orders.jsonl, rejections.jsonl.

System-actor rows (kill-switch state events, reconciliation mismatches)
journal with ``strategy_id="system:<actor>"`` and ``symbol="(account)"`` so
the S3 attribution invariant stays universal and checkable.
"""

from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger("ayumi.ame.journal")

#: Journal row schema tag.
JOURNAL_SCHEMA = "ame.journal/1"

#: Journal file names (golden spec §6).
DECISIONS = "decisions.jsonl"
ORDERS = "orders.jsonl"
REJECTIONS = "rejections.jsonl"
JOURNAL_FILES = (DECISIONS, ORDERS, REJECTIONS)

#: AME-7/S3 attribution set — every row, every file, no exceptions.
REQUIRED_ATTRIBUTION = ("strategy_id", "symbol", "tf", "ts", "reason")

#: System actor attribution (kill switch, reconciliation — not slot decisions).
SYSTEM_ACTOR = "system:kill-switch"
RECONCILIATION_ACTOR = "system:reconciliation"
ACCOUNT_SYMBOL = "(account)"


def utc_now_iso() -> str:
    """UTC ISO-8601 timestamp (single clock source for journal rows)."""
    return datetime.now(timezone.utc).isoformat()


class JournalBus:
    """Append-only JSONL writer for one account's journals.

    Every append is a single committed line (flush per row) under a lock,
    so concurrent engine threads never interleave partial rows.
    """

    def __init__(self, log_dir: Path) -> None:
        self._dir = Path(log_dir)
        self._lock = threading.Lock()

    # ── write path ──────────────────────────────────────────────────────────

    def _append(self, name: str, row: dict) -> dict:
        row = dict(row)
        row.setdefault("schema", JOURNAL_SCHEMA)
        row.setdefault("ts", utc_now_iso())
        # Presence-based: tf=0 is a VALID attribution (system-actor rows),
        # but None/"" never is (AME-7/S3).
        missing = [k for k in REQUIRED_ATTRIBUTION if row.get(k) is None or row[k] == ""]
        if missing:
            # Fail loud: an unattributed row must never reach disk (AME-7/S3).
            raise ValueError(f"journal row missing attribution {missing}: {row!r}")
        line = json.dumps(row, sort_keys=True)
        with self._lock:
            self._dir.mkdir(parents=True, exist_ok=True)
            with open(self._dir / name, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
                fh.flush()
        return row

    # ── typed row helpers (attribution fields are keyword-mandatory) ───────

    def journal_decision(
        self, *, strategy_id: str, symbol: str, tf: int, reason: str,
        decision: str, gate: str | None = None, kind: str = "risk_decision",
        detail: dict | None = None,
    ) -> dict:
        """One risk decision (allow/reject + which gate decided it)."""
        row = {
            "kind": kind, "strategy_id": strategy_id, "symbol": symbol,
            "tf": int(tf), "reason": reason, "decision": decision,
            "gate": gate,
        }
        if detail is not None:
            row["detail"] = detail
        return self._append(DECISIONS, row)

    def journal_rejection(
        self, *, strategy_id: str, symbol: str, tf: int, reason: str,
        gate: str, kind: str = "risk_rejection", severity: str | None = None,
        detail: dict | None = None,
    ) -> dict:
        """One rejection; ``gate`` records WHICH gate rejected (REQ AME-5).

        ``severity="P0"`` is reserved for reconciliation mismatches (AME-15).
        """
        row = {
            "kind": kind, "strategy_id": strategy_id, "symbol": symbol,
            "tf": int(tf), "reason": reason, "gate": gate,
        }
        if severity is not None:
            row["severity"] = severity
        if detail is not None:
            row["detail"] = detail
        return self._append(REJECTIONS, row)

    def journal_order(
        self, *, strategy_id: str, symbol: str, tf: int, reason: str,
        label: str, order_ref: str | None = None, open_position: bool = True,
        detail: dict | None = None,
    ) -> dict:
        """One submitted order with its broker attribution label (AME-7)."""
        row = {
            "kind": "order", "strategy_id": strategy_id, "symbol": symbol,
            "tf": int(tf), "reason": reason, "label": label,
            "open_position": bool(open_position),
        }
        if order_ref is not None:
            row["order_ref"] = str(order_ref)
        if detail is not None:
            row["detail"] = detail
        return self._append(ORDERS, row)

    # ── read path (S3 automated check + reconciliation) ─────────────────────

    def read_rows(self, name: str) -> list[dict]:
        """Read every row of one journal (oldest first); missing file = []."""
        path = self._dir / name
        if not path.exists():
            return []
        rows: list[dict] = []
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    rows.append(json.loads(line))
        return rows


def s3_attribution_violations(journal_dir: Path) -> dict[str, list[str]]:
    """S3 automated check: attribution gaps across the journal FILES.

    Returns ``{file: [descriptions]}`` — empty when 100% of rows in every
    journal carry the full AME-7 attribution set (strategy id, symbol, tf,
    ts, reason). A non-empty result is an S3 failure.
    """
    violations: dict[str, list[str]] = {}
    for name in JOURNAL_FILES:
        path = Path(journal_dir) / name
        if not path.exists():
            continue
        bad: list[str] = []
        with open(path, "r", encoding="utf-8") as fh:
            for lineno, line in enumerate(fh, start=1):
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError as exc:
                    bad.append(f"line {lineno}: unparsable JSON: {exc}")
                    continue
                gaps = [
                    k for k in REQUIRED_ATTRIBUTION
                    if row.get(k) is None or row[k] == ""
                ]
                if gaps:
                    bad.append(f"line {lineno}: missing {gaps}")
        if bad:
            violations[name] = bad
    return violations
