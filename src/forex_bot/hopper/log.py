"""Append-only hopper audit log (design tenet 6 — the hopper is auditable).

Every brief emission, score, band change and (post-calibration) promotion is
a JSON row in ``data/research/hopper_log.jsonl``. No ephemeral state.
"""

from __future__ import annotations

import datetime as _dt
import json
import pathlib
from typing import Any


class HopperLog:
    def __init__(self, path: str | pathlib.Path = "data/research/hopper_log.jsonl") -> None:
        self.path = pathlib.Path(path)

    def append(self, event: str, payload: dict[str, Any]) -> dict[str, Any]:
        row = {
            "ts": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
            "event": event,
            **payload,
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, sort_keys=True) + "\n")
        return row

    def rows(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        out: list[dict[str, Any]] = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                out.append(json.loads(line))
        return out

    def verify_no_unexplained_transitions(self) -> list[str]:
        """W2->W2 gate helper: flag rows whose band worsened without an emit/score event."""
        problems: list[str] = []
        prev_band: dict[str, str] = {}
        for row in self.rows():
            brief = row.get("brief_uuid")
            band = row.get("band")
            if band and brief in prev_band and band != prev_band[brief]:
                if row.get("event") not in {"scored", "emitted", "rescored"}:
                    problems.append(f"{brief}: {prev_band[brief]} -> {band} without score event")
            if band:
                prev_band[brief] = band
        return problems
