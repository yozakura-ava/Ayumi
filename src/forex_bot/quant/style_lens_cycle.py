"""Style-lens cycle runner (card 7dad0e05, spec §4-A3 + §10-R2/R4/R5).

One cycle step, end-to-end and mechanically enforced:

  1. PULL-TOP     — FIFO by lens rotation (priority formula dropped per
                    §10 MINOR resolution); refuses a terminal/empty pull.
  2. PRE-REGISTER — sha256 anchor of the canonical test-spec JSON committed
                    to the ledger BEFORE execution, with the pinned duckdb
                    snapshot sha (copy-then-read, sha16).
  3. TEST         — runner refuses unanchored hypotheses; evaluation goes
                    through the PINNED screening gate module (single
                    source of truth; HARD-FAIL when cost_model_for is None).
  4. HANDOFF      — adversarial review handoff artifact for an independent
                    reviewer session (§10-R5 structural independence).
  5. VERDICT      — ledger verdict pass OR kill, both terminal. Park is a
                    non-terminal holding state for missing data.

No live-unit changes: this runner is research-only (spec REQ-7).
"""
from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
import json
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

from quant.adversarial_checklist import validate_review
from quant.hypotheses_ledger import HypothesesLedger, LedgerError
from quant.screening_gate import ScreeningGateHardFail, evaluate

CYCLE_VERSION = "style_lens_cycle_v1"
STYLE_LENSES = (
    "aqr_cross_sectional",
    "quant_macro_regime",
    "volatility_structure",
    "microstructure_session",
    "stat_arb_pairs",
    "lopez_de_prado_path",
)


def pin_snapshot(db_path: str | Path, workdir: str | Path) -> dict:
    """Copy-then-read: copy the duckdb file, hash the COPY (sha16), and
    return {snapshot_path, sha16}. Tests must run against the copy."""
    import shutil

    src, dst_dir = Path(db_path), Path(workdir)
    dst_dir.mkdir(parents=True, exist_ok=True)
    dst = dst_dir / f"snapshot-{hashlib.sha256(str(src).encode()).hexdigest()[:8]}.duckdb"
    shutil.copy2(src, dst)
    sha16 = hashlib.sha256(dst.read_bytes()).hexdigest()[:16]
    return {"snapshot_path": str(dst), "sha16": sha16}


class CycleRunner:
    def __init__(self, ledger: HypothesesLedger):
        self.ledger = ledger
        self._lens_cursor = 0

    # -- 1. pull ------------------------------------------------------

    def pull_top(self, lens: Optional[str] = None) -> dict:
        """FIFO by lens rotation; raises when the backlog is empty."""
        if lens is None:
            order = STYLE_LENSES
            for _ in range(len(order)):
                candidate = self.ledger.top_backlog(order[self._lens_cursor % len(order)])
                self._lens_cursor += 1
                if candidate:
                    return candidate
            raise LedgerError("backlog exhausted across all lenses")
        candidate = self.ledger.top_backlog(lens)
        if candidate is None:
            raise LedgerError(f"no backlog hypothesis for lens {lens!r}")
        return candidate

    # -- 2-3. pre-register + test --------------------------------------

    def run_hypothesis(
        self,
        hypothesis_id: str,
        test_spec: Mapping[str, Any],
        snapshot: Mapping[str, str],
        backtest_fn: Callable[[dict], dict],
    ) -> dict:
        """Pre-register, execute via the pinned gate, return cycle record.

        `backtest_fn(test_spec)` must return
        {trades, window_start, window_end, symbol, headline: {...}}.
        """
        self.ledger.pre_register(
            hypothesis_id,
            dict(test_spec),
            snapshot_sha=snapshot.get("sha16"),
        )
        entry = self.ledger.get(hypothesis_id)
        prereg = self.ledger.require_anchored(entry)
        if prereg.get("snapshot_sha") != snapshot.get("sha16"):
            raise LedgerError(
                f"{hypothesis_id}: snapshot mismatch — execution must run on the "
                f"pinned snapshot sha16={prereg.get('snapshot_sha')} (§10-R4)"
            )
        try:
            result = backtest_fn(copy.deepcopy(entry["pre_registered_test"]))
            # RW-4: prove the pinned snapshot file still hashes to the pin
            # at execution completion (runtime read verification).
            snap_path = snapshot.get("snapshot_path")
            if snap_path and Path(snap_path).exists():
                completed_sha16 = hashlib.sha256(Path(snap_path).read_bytes()).hexdigest()[:16]
                if completed_sha16 != prereg["snapshot_sha"]:
                    raise LedgerError(
                        f"{hypothesis_id}: pinned snapshot MODIFIED during "
                        f"execution (sha16 {completed_sha16} != "
                        f"{prereg['snapshot_sha']}) — evidence refused"
                    )
        except ScreeningGateHardFail as exc:
            self.ledger.transition(
                hypothesis_id, "parked", reason=f"screening-gate hard-fail: {exc}"
            )
            return {
                "hypothesis_id": hypothesis_id,
                "stage": "hard_fail",
                "detail": str(exc),
            }

        gate = evaluate(
            symbol=result["symbol"],
            trades=result["trades"],
            window_start=result["window_start"],
            window_end=result["window_end"],
        )
        self.ledger.write_evidence(
            hypothesis_id,
            {
                "headline": result.get("headline", {}),
                "gate": gate.to_dict(),
                "trades_per_month": gate.checks["trades_per_month"],
                "snapshot_sha": snapshot.get("sha16"),
            },
        )
        return {
            "hypothesis_id": hypothesis_id,
            "stage": "tested",
            "gate_passed": gate.passed,
            "gate": gate.to_dict(),
            "review_handoff": self.review_handoff(hypothesis_id),
        }

    # -- 4. adversarial handoff ----------------------------------------

    def review_handoff(self, hypothesis_id: str) -> dict:
        """Artifact handed to the independent reviewer session (§10-R5)."""
        entry = self.ledger.get(hypothesis_id)
        if entry is None or entry.get("evidence") is None:
            raise LedgerError(f"{hypothesis_id}: handoff requires executed evidence")
        return {
            "handoff_version": CYCLE_VERSION,
            "hypothesis_id": hypothesis_id,
            "statement": entry["statement"],
            "style_lens": entry["style_lens"],
            "preregistration_sha256": entry["preregistration"]["test_spec_sha256"],
            "snapshot_sha": entry["preregistration"]["snapshot_sha"],
            "evidence": entry["evidence"],
            "reviewer_instructions": (
                "Independent reviewer session: attack the hypothesis on the "
                "10-item adversarial checklist; recompute headline numbers "
                "from evidence.payload; return a verdict artifact validated "
                "by adversarial_checklist.validate_review."
            ),
        }

    # -- 5. verdict ------------------------------------------------------

    def apply_review(self, review: Mapping[str, Any], *, evidence_payload: Optional[dict] = None) -> dict:
        """Validate the reviewer artifact and record the terminal verdict.

        pass -> ledger `passed`; fail -> ledger `killed` with reasons.
        Both are terminal; park requires a stated data-availability reason
        and stays non-terminal.

        When `evidence_payload` is not supplied, the reviewer's `recomputed`
        values are checked against the ledger's write-once evidence payload.
        """
        hid = review.get("hypothesis_id")
        if not hid:
            raise ChecklistError("review artifact must carry hypothesis_id")
        entry = self.ledger.get(hid)
        if entry is None or entry.get("evidence") is None:
            raise LedgerError(f"{hid}: review requires executed evidence")
        payload = evidence_payload if evidence_payload is not None else entry["evidence"]["payload"]
        # Reviewer recomputation targets the headline numbers block when present.
        payload = payload.get("headline", payload) if isinstance(payload, dict) else payload
        validated = validate_review(review, evidence_payload=payload)
        self.ledger.record_review(hid, validated)
        if validated["verdict"] == "pass":
            self.ledger.verdict(hid, "passed", "adversarial review PASS (checklist v1, all items clean)")
        else:
            self.ledger.verdict(
                hid,
                "killed",
                "adversarial review FAIL: " + ", ".join(validated["failed_items"]),
            )
        return validated
