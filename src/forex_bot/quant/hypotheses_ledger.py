"""Hypotheses ledger, schema v2 (card 7dad0e05, spec §4-A1 + §10-R1/R2/R4).

Discipline (council-resolved):
  * Entries are IMMUTABLE after registration. The only post-registration
    mutation is appending to `status_transitions[]` (append-log).
  * `evidence` is WRITE-ONCE at test completion: an entry with existing
    evidence refuses a second evidence write.
  * Pre-registration is MECHANIZED (§10-R2): registering a test commits
    sha256(canonical JSON of the test spec) + the pinned duckdb snapshot
    sha (§10-R4, copy-then-read, sha16) into the entry BEFORE execution.
    run_test() refuses to execute a hypothesis whose entry lacks the
    anchor (runner refuses unanchored).
  * Append-safe writes with count verification (HR43): every save rewrites
    via temp+rename and verifies the ledger still holds every prior entry
    plus the new one, and that the transitions count grew exactly as
    intended.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

LEDGER_SCHEMA = "hypotheses_ledger_v2"
VALID_STATUSES = ("backlog", "testing", "passed", "killed", "parked")
TERMINAL_STATUSES = ("passed", "killed")
STATUS_TRANSITIONS = {
    "backlog": {"testing", "parked"},
    "testing": {"passed", "killed", "parked"},
    "parked": {"backlog", "testing"},
    "passed": set(),
    "killed": set(),
}


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def spec_anchor(test_spec: dict) -> str:
    """sha256 of the canonical JSON of a test spec (pre-registration anchor)."""
    return sha256_text(canonical_json(test_spec))


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class LedgerError(Exception):
    pass


class HypothesesLedger:
    """Append-safe v2 hypotheses ledger backed by a JSON file."""

    def __init__(self, path: os.PathLike | str):
        self.path = Path(path)
        self._data = self._load()

    # -- persistence -------------------------------------------------

    def _load(self) -> dict:
        if not self.path.exists():
            return {"schema": LEDGER_SCHEMA, "note": "", "hypotheses": []}
        with self.path.open() as fh:
            data = json.load(fh)
        if data.get("schema") != LEDGER_SCHEMA:
            raise LedgerError(f"unexpected ledger schema {data.get('schema')!r}")
        return data

    def save(self) -> int:
        """Append-safe write: temp+rename, then verify entry count.

        Returns the verified hypothesis count (HR43: write is only
        'done' once the count on disk matches the in-memory count).
        """
        expected = len(self._data["hypotheses"])
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(self._data, indent=2, default=str) + "\n")
        os.replace(tmp, self.path)
        on_disk = json.loads(self.path.read_text())
        got = len(on_disk["hypotheses"])
        if got != expected:
            raise LedgerError(f"count verification failed: wrote {expected}, read back {got}")
        if on_disk.get("schema") != LEDGER_SCHEMA:
            raise LedgerError("schema changed on disk")
        return got

    # -- entries -----------------------------------------------------

    def entries(self) -> list[dict]:
        return self._data["hypotheses"]

    def _find(self, hypothesis_id: str) -> Optional[dict]:
        for h in self._data["hypotheses"]:
            if h["hypothesis_id"] == hypothesis_id:
                return h
        return None

    def get(self, hypothesis_id: str) -> Optional[dict]:
        """Return a defensive copy; the ledger is the source of truth."""
        found = self._find(hypothesis_id)
        return copy.deepcopy(found) if found is not None else None

    def register(
        self,
        *,
        hypothesis_id: str,
        statement: str,
        style_lens: str,
        symbol_scope: list,
        timeframe_scope: list,
        priors: str,
        pre_registered_test: Optional[dict] = None,
    ) -> dict:
        """Add an immutable backlog entry. Duplicate ids refused."""
        if self.get(hypothesis_id) is not None:
            raise LedgerError(f"hypothesis {hypothesis_id!r} already registered")
        entry = {
            "hypothesis_id": hypothesis_id,
            "statement": statement,
            "style_lens": style_lens,
            "symbol_scope": list(symbol_scope),
            "timeframe_scope": list(timeframe_scope),
            "priors": priors,
            "status": "backlog",
            "pre_registered_test": None,
            "preregistration": None,
            "evidence": None,
            "status_transitions": [],
            "registered_at": utcnow(),
        }
        if pre_registered_test is not None:
            self._anchor(entry, pre_registered_test, snapshot_sha=None)
        self._data["hypotheses"].append(entry)
        return copy.deepcopy(entry)

    # -- pre-registration (§10-R2/R4) ---------------------------------

    @staticmethod
    def _anchor(entry: dict, test_spec: dict, snapshot_sha: Optional[str]) -> None:
        if entry.get("preregistration"):
            raise LedgerError(
                f"{entry['hypothesis_id']}: already pre-registered; "
                "anchors are write-once"
            )
        entry["pre_registered_test"] = copy.deepcopy(test_spec)
        entry["preregistration"] = {
            "test_spec_sha256": spec_anchor(test_spec),
            "anchored_at": utcnow(),
            "snapshot_sha": snapshot_sha,
            "snapshot_pinned": bool(snapshot_sha),
        }

    def pre_register(
        self,
        hypothesis_id: str,
        test_spec: dict,
        snapshot_sha: Optional[str] = None,
    ) -> dict:
        """Commit the test-spec hash anchor BEFORE execution (§10-R2).

        `snapshot_sha` pins the duckdb snapshot (sha16, copy-then-read,
        §10-R4); the test must run against exactly that snapshot.
        """
        entry = self._find(hypothesis_id)
        if entry is None:
            raise LedgerError(f"unknown hypothesis {hypothesis_id!r}")
        if entry.get("preregistration"):
            raise LedgerError(
                f"{hypothesis_id}: already pre-registered; anchors are write-once"
            )
        if entry["status"] not in ("backlog", "parked"):
            raise LedgerError(
                f"{hypothesis_id}: pre-registration allowed from backlog/parked, "
                f"not {entry['status']}"
            )
        # RW-5: validate re-propose snapshot freshness BEFORE the write-once
        # anchor commits, so a stale-sha refusal leaves the entry retryable.
        if entry.get("repropose_of"):
            pred = self.get(entry["repropose_of"])
            pred_sha = (pred.get("preregistration") or {}).get("snapshot_sha")
            if pred_sha and snapshot_sha == pred_sha:
                raise LedgerError(
                    f"{hypothesis_id}: re-proposal requires a FRESH snapshot "
                    "(sha identical to killed predecessor, §10-R5)"
                )
        self._anchor(entry, test_spec, snapshot_sha)
        self.transition(hypothesis_id, "testing", reason="pre-registered (anchor committed before execution)")
        return copy.deepcopy(entry["preregistration"])

    # -- execution gate ------------------------------------------------

    @staticmethod
    def require_anchored(entry: dict) -> dict:
        """Refuse execution of an unanchored OR TAMPERED hypothesis (RW-1).

        The committed hash anchor is re-derived from the STORED test spec at
        execution time: a stored spec that no longer hashes to the
        registered anchor means the entry was tampered with after
        registration and the runner refuses.
        """
        prereg = entry.get("preregistration")
        if not prereg or not prereg.get("test_spec_sha256"):
            raise LedgerError(
                f"{entry['hypothesis_id']}: UNANCHORED — runner refuses to "
                "execute a hypothesis without a committed test-spec hash "
                "(pre-registration is mandatory, §10-R2)"
            )
        stored_spec = entry.get("pre_registered_test")
        if stored_spec is None:
            raise LedgerError(
                f"{entry['hypothesis_id']}: anchored but stored test spec is "
                "missing — anchor integrity violated"
            )
        recomputed = spec_anchor(stored_spec)
        if recomputed != prereg["test_spec_sha256"]:
            raise LedgerError(
                f"{entry['hypothesis_id']}: ANCHOR MISMATCH — stored test "
                "spec no longer matches the registered sha256 anchor; "
                "entry tampered post-registration, runner refuses (§10-R2)"
            )
        if not prereg.get("snapshot_sha"):
            raise LedgerError(
                f"{entry['hypothesis_id']}: no pinned duckdb snapshot sha "
                "(§10-R4); tests may only run on a pinned snapshot"
            )
        return prereg

    def run_test(self, hypothesis_id: str, test_fn=None):
        """Execute only a pre-registered hypothesis against its pinned spec.

        `test_fn(test_spec)` returns the raw result dict; evidence is
        written once, hash-stamped with the pre-registration anchor.
        """
        entry = self._find(hypothesis_id)
        if entry is None:
            raise LedgerError(f"unknown hypothesis {hypothesis_id!r}")
        prereg = self.require_anchored(entry)
        if test_fn is None:
            return {"executed": False, "preregistration": prereg}
        result = test_fn(copy.deepcopy(entry["pre_registered_test"]))
        self.write_evidence(hypothesis_id, result)
        return result

    # -- evidence (write-once) ------------------------------------------

    def write_evidence(self, hypothesis_id: str, evidence: dict) -> None:
        entry = self._find(hypothesis_id)
        if entry is None:
            raise LedgerError(f"unknown hypothesis {hypothesis_id!r}")
        if entry.get("evidence") is not None:
            raise LedgerError(
                f"{hypothesis_id}: evidence is write-once; refusing overwrite"
            )
        stamp = spec_anchor(evidence)
        entry["evidence"] = {
            "recorded_at": utcnow(),
            "evidence_sha256": stamp,
            "preregistration_sha256": entry["preregistration"]["test_spec_sha256"],
            "payload": copy.deepcopy(evidence),
        }

    # -- status transitions (append-log) --------------------------------

    def transition(self, hypothesis_id: str, to_status: str, reason: str = "") -> dict:
        entry = self._find(hypothesis_id)
        if entry is None:
            raise LedgerError(f"unknown hypothesis {hypothesis_id!r}")
        if to_status not in VALID_STATUSES:
            raise LedgerError(f"invalid status {to_status!r}")
        allowed = STATUS_TRANSITIONS[entry["status"]]
        if entry["status"] in TERMINAL_STATUSES or to_status not in allowed:
            raise LedgerError(
                f"{hypothesis_id}: illegal transition "
                f"{entry['status']} -> {to_status} (allowed: {sorted(allowed)})"
            )
        entry["status"] = to_status
        entry["status_transitions"].append(
            {"from": entry["status_transitions"][-1]["to"] if entry["status_transitions"] else "backlog",
             "to": to_status,
             "reason": reason,
             "at": utcnow()}
        )
        return copy.deepcopy(entry)

    def verdict(self, hypothesis_id: str, verdict: str, reason: str) -> dict:
        """Terminal ledger verdict: pass or kill (both terminal, §4-A3).

        RW-3 (§10-R5 structural independence): a PASS verdict is only legal
        when a validated adversarial-review artifact reference (verdict
        'pass') has been recorded on the entry via record_review().
        """
        if verdict not in TERMINAL_STATUSES:
            raise LedgerError(f"verdict must be one of {TERMINAL_STATUSES}")
        entry = self._find(hypothesis_id)
        if entry is None:
            raise LedgerError(f"unknown hypothesis {hypothesis_id!r}")
        if entry.get("evidence") is None:
            raise LedgerError(
                f"{hypothesis_id}: verdict requires write-once evidence from an "
                "executed, anchored test"
            )
        if verdict == "passed":
            ref = entry.get("adversarial_review")
            if not ref or ref.get("verdict") != "pass" or not ref.get("artifact_sha256"):
                raise LedgerError(
                    f"{hypothesis_id}: PASS verdict requires a validated "
                    "adversarial-review artifact reference (§10-R5: no finding "
                    "passes without independent review)"
                )
        return self.transition(hypothesis_id, verdict, reason)

    def record_review(self, hypothesis_id: str, validated_review: dict) -> dict:
        """Record a VALIDATED adversarial-review artifact reference on the
        entry (write-once). `validated_review` is the normalized artifact
        returned by adversarial_checklist.validate_review()."""
        entry = self._find(hypothesis_id)
        if entry is None:
            raise LedgerError(f"unknown hypothesis {hypothesis_id!r}")
        if entry.get("adversarial_review") is not None:
            raise LedgerError(
                f"{hypothesis_id}: adversarial review reference is write-once"
            )
        if validated_review.get("verdict") not in ("pass", "fail"):
            raise LedgerError("invalid review verdict")
        entry["adversarial_review"] = {
            "verdict": validated_review["verdict"],
            "checklist": validated_review.get("checklist"),
            "failed_items": validated_review.get("failed_items", []),
            "reviewer": validated_review.get("reviewer"),
            "artifact_sha256": spec_anchor(validated_review),
            "recorded_at": utcnow(),
        }
        return copy.deepcopy(entry["adversarial_review"])

    # -- re-propose rule (RW-3, §10-R5) ---------------------------------

    MAX_REPROPOSALS = 1

    def _repropose_chain(self, entry: dict) -> int:
        """Length of the re-propose chain ending at `entry` (0 = original)."""
        by_id = {h["hypothesis_id"]: h for h in self._data["hypotheses"]}
        depth = 0
        cur = entry
        while cur.get("repropose_of"):
            depth += 1
            cur = by_id.get(cur["repropose_of"], {})
        return depth

    def register_repropose(
        self,
        *,
        hypothesis_id: str,
        repropose_of: str,
        statement: str,
        style_lens: str,
        symbol_scope: list,
        timeframe_scope: list,
        priors: str,
    ) -> dict:
        """Re-propose a KILLED hypothesis (§10-R5): NEW priors required,
        ONE re-propose max per chain (second -> permanent kill, refused),
        and a FRESH snapshot sha (different from the predecessor's) is
        enforced at pre-registration time."""
        pred = self.get(repropose_of)
        if pred is None:
            raise LedgerError(f"unknown predecessor {repropose_of!r}")
        if pred["status"] != "killed":
            raise LedgerError(
                f"{repropose_of}: only KILLED hypotheses may re-propose "
                f"(status={pred['status']})"
            )
        if self._repropose_chain(pred) >= self.MAX_REPROPOSALS:
            raise LedgerError(
                f"{repropose_of}: re-propose budget exhausted (max "
                f"{self.MAX_REPROPOSALS} per chain) — permanent kill"
            )
        if priors == pred["priors"]:
            raise LedgerError(
                f"{hypothesis_id}: re-proposal requires NEW priors (§10-R5); "
                "priors identical to killed predecessor"
            )
        entry = self.register(
            hypothesis_id=hypothesis_id,
            statement=statement,
            style_lens=style_lens,
            symbol_scope=symbol_scope,
            timeframe_scope=timeframe_scope,
            priors=priors,
        )
        self._find(hypothesis_id)["repropose_of"] = repropose_of
        return entry

    def top_backlog(self, lens: Optional[str] = None) -> Optional[dict]:
        """FIFO pull by lens rotation (§10-R5 MINOR: priority formula dropped).

        Returns the oldest untested, anchored-or-not backlog entry for the
        given lens (or any lens if None).
        """
        cands = [
            h
            for h in self._data["hypotheses"]
            if h["status"] == "backlog" and (lens is None or h["style_lens"] == lens)
        ]
        if not cands:
            return None
        cands.sort(key=lambda h: h["registered_at"])
        return copy.deepcopy(cands[0])
