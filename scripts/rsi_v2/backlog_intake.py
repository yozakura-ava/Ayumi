"""Backlog v2 intake API (B2-3, design §8; RSI2-6).

File-backed, append-only intake for research hypotheses. The Desk UI remains
Ava's surface; THIS module is the write path the Desk (and the mining job)
calls. Store layout (all writes atomic + checksum sidecars, B1 discipline):

    <store_dir>/hypotheses.jsonl    # append-only registered records
    <store_dir>/novelty_index.json  # canonical tuple -> status + cycle quotas
    <store_dir>/quarantines.jsonl   # RSI2-14 quarantine records (reask input)

Validation chain (design §8 — EXACT order, each step fail-loud, naming the
step and the refusal):

  1 schema             exact schema string + required fields
  2 source class       {MINED, ADVERSARIAL, STYLE-LENS, EXTERNAL, OWNER}
  3 novelty gate       canonical tuple (Q4: sorted predicates + direction +
                       population) absent from the index in ANY status;
                       quarantined tuples refused unless payload carries a
                       new_evidence block (reask discipline, RSI2-14)
  4 consensus prior    non-empty why_here + why_now + citations REQUIRED
  5 partitions         discovery refs resolve to registry records; evaluation
                       windows disjoint from ALL registry spans (named on
                       refusal); evaluation source class per Q3 ruling
                       (b0-exactly-replayable | live-emitted — approximate
                       NEVER); record frozen
  6 quotas             cycle-scope: <=30% per source class, <=30% per factor
                       family (population.family), <=3 per shared factor
                       (predicate feature) per RSI2-14; over-quota REFUSES
                       with the quota report (Q5)
  7 pre-registration   falsifiable statement + test_plan_ref +
                       minimum_effect_r >= 0.10 (RSI2-7 floor) + frozen gates
                       (rr_floor_hash, config_hash, population_lock) hashed
                       into partition_sha256
  8 append             {record} + index + quota counters updated atomically

Registered record = payload + {hypothesis_id (sha256[:16]), intake_ts_utc,
partition_sha256, novelty_id, quota_state_at_intake, status: "registered"}.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from rsi_v2 import artifacts as A
from rsi_v2 import partitions as P

BACKLOG_SCHEMA = "ayumi-backlog-hypothesis-v2"
SOURCE_CLASSES = ("MINED", "ADVERSARIAL", "STYLE-LENS", "EXTERNAL", "OWNER")
#: RSI2-7 verbatim floor.
MINIMUM_EFFECT_R_FLOOR = 0.10
#: percentage quotas carry a floor-of-3 cap (a rigid 30% vacuously refuses
#: every registration in a small cycle); the <=3 shared-factor cap always
#: binds. See _pct_gate.
QUOTA_PERCENT_FLOOR = 3
REQUIRED_PAYLOAD_FIELDS = (
    "schema", "proposed_by", "cycle_id", "source_class", "tuple",
    "consensus_prior", "partitions", "preregistration",
)


class IntakeError(RuntimeError):
    """Loud intake refusal (names the chain step + the reason)."""


# ---------------------------------------------------------------------------
# canonical novelty tuple (Q4)
# ---------------------------------------------------------------------------
def canonical_tuple(payload: dict[str, Any]) -> dict[str, Any]:
    """Q4 canonicalization: sorted feature predicates + direction +
    population. Any serialization drift hashes to the SAME novelty id."""
    t = payload["tuple"]
    preds = sorted(
        ({"feature": p["feature"], "op": p["op"], "value": p["value"]}
         for p in t["feature_predicates"]),
        key=lambda p: json.dumps(p, sort_keys=True))
    return {
        "feature_predicates": preds,
        "direction": t["direction"],
        "population": t["population"],
    }


def novelty_id(payload: dict[str, Any]) -> str:
    blob = json.dumps(canonical_tuple(payload), sort_keys=True).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:16]


def _tuple_ref(payload: dict[str, Any]) -> str:
    return json.dumps(canonical_tuple(payload), sort_keys=True)


# ---------------------------------------------------------------------------
# store primitives
# ---------------------------------------------------------------------------
class _Store:
    def __init__(self, store_dir: Path):
        self.dir = Path(store_dir)
        self.hypotheses_path = self.dir / "hypotheses.jsonl"
        self.index_path = self.dir / "novelty_index.json"
        self.quarantines_path = self.dir / "quarantines.jsonl"

    def load_index(self) -> dict[str, Any]:
        if not self.index_path.exists():
            return {"schema": "ayumi-novelty-index-v1", "tuples": {}, "cycles": {}}
        idx = json.loads(self.index_path.read_text(encoding="utf-8"))
        if idx.get("schema") != "ayumi-novelty-index-v1":
            raise IntakeError(
                f"novelty index schema {idx.get('schema')!r} foreign — refusing")
        return idx

    def save_index(self, idx: dict[str, Any]) -> None:
        A.write_json_atomic(self.index_path, idx)
        A.write_checksum_sidecar(self.index_path)

    def append_jsonl(self, path: Path, record: dict[str, Any]) -> None:
        existing = path.read_bytes() if path.exists() else b""
        line = (json.dumps(record, sort_keys=True) + "\n").encode("utf-8")
        A.write_atomic(path, existing + line)
        A.write_checksum_sidecar(path)

    def read_jsonl(self, path: Path) -> list[dict[str, Any]]:
        if not path.exists():
            return []
        out = []
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                out.append(json.loads(line))
        return out


# ---------------------------------------------------------------------------
# registration (the 8-step chain)
# ---------------------------------------------------------------------------
def register_hypothesis(payload: dict[str, Any], *, store_dir: Path,
                        registry: dict[str, Any], now: datetime | None = None
                        ) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    store = _store_or_raise(store_dir)
    idx = store.load_index()

    # -- 1 schema -----------------------------------------------------------
    for field in REQUIRED_PAYLOAD_FIELDS:
        if field not in payload:
            raise IntakeError(f"[1 schema] missing required field {field!r}")
    if payload["schema"] != BACKLOG_SCHEMA:
        raise IntakeError(f"[1 schema] schema {payload['schema']!r} != "
                          f"{BACKLOG_SCHEMA!r}")

    # -- 2 source class ------------------------------------------------------
    if payload["source_class"] not in SOURCE_CLASSES:
        raise IntakeError(f"[2 source class] {payload['source_class']!r} not in "
                          f"{list(SOURCE_CLASSES)}")

    # -- 3 novelty gate (Q4; quarantine reask discipline) --------------------
    nid = novelty_id(payload)
    known = idx["tuples"].get(nid)
    new_evidence = payload.get("new_evidence")
    if known is not None:
        if known["status"] == "quarantined" and new_evidence:
            pass  # reask: recorded new evidence unlocks a QUARANTINED tuple
        else:
            raise IntakeError(
                f"[3 novelty] tuple already known (status={known['status']!r}, "
                f"hypothesis={known.get('hypothesis_id')!r}) — REJECT non-novel"
                + ("" if new_evidence else
                   "; quarantined tuples require a recorded new_evidence block "
                   "(RSI2-14 reask discipline)"))

    # -- 4 consensus prior ----------------------------------------------------
    cp = payload.get("consensus_prior") or {}
    for f in ("why_here", "why_now"):
        if not isinstance(cp.get(f), str) or not cp[f].strip():
            raise IntakeError(f"[4 consensus prior] {f} must be non-empty "
                              "(why here, why now — RSI2-6)")
    if not cp.get("citations"):
        raise IntakeError("[4 consensus prior] citations required")

    # -- 5 partitions ----------------------------------------------------------
    parts = payload["partitions"]
    reg = parts.get("registration") or {}
    frozen_gates = reg.get("frozen_gates") or {}
    for g in ("rr_floor_hash", "config_hash", "population_lock"):
        if not isinstance(frozen_gates.get(g), str) or not frozen_gates[g]:
            raise IntakeError(f"[5 partitions] frozen gate {g!r} missing/empty "
                              "(pre-registration freeze)")
    try:
        _check_partitions(payload, parts, registry)
    except P.PartitionError as exc:
        raise IntakeError(f"[5 partitions] {exc}") from exc
    # step-5 locals needed by the freeze step (derived, not guessed)
    span_refs = payload["partitions"]["discovery"]["span_refs"]
    frozen_gates = payload["partitions"]["registration"]["frozen_gates"]
    evaluation = payload["partitions"]["evaluation"]
    registry_by_cohort = {rec["cohort"]: rec
                          for rec in registry.get("records", [])}

# -- 6 quotas (Q5: refuse with report) ---------------------------------------
    cycle = payload["cycle_id"]
    cycles = idx["cycles"].setdefault(cycle, {
        "total": 0, "source_class": {}, "family": {}, "features": {}})
    total_after = cycles["total"] + 1

    def _pct_gate(kind: str, key: str) -> None:
        count = cycles[kind].get(key, 0) + 1
        # <=30% of the cycle, with a floor-of-3: a rigid 30% vacuously
        # refuses EVERY registration in a small cycle (1/1 = 100%), so the
        # percent gate binds only from cycle size ~10 up; below it the
        # diversity intent is carried by the <=3 shared-factor cap.
        cap = max(QUOTA_PERCENT_FLOOR, int(0.30 * total_after))
        if count > cap:
            raise IntakeError(
                f"[6 quotas] {kind} {key!r} would hold {count}/{total_after} "
                f"of cycle {cycle!r} (> 30%, cap {cap}) — refused with quota "
                "report; re-submit next cycle (Q5)")

    _pct_gate("source_class", payload["source_class"])
    family = (payload["tuple"].get("population") or {}).get("family")
    if family:
        _pct_gate("family", family)
    for pred in payload["tuple"]["feature_predicates"]:
        count = cycles["features"].get(pred["feature"], 0) + 1
        if count > 3:
            raise IntakeError(
                f"[6 quotas] shared factor {pred['feature']!r} would reach "
                f"{count} hypotheses in cycle {cycle!r} (> 3, RSI2-14 "
                "correlation cap) — refused; re-submit next cycle (Q5)")

    # -- 7 pre-registration ------------------------------------------------------
    pre = payload.get("preregistration") or {}
    if not isinstance(pre.get("hypothesis_statement"), str) or \
            not pre["hypothesis_statement"].strip():
        raise IntakeError("[7 pre-registration] hypothesis_statement must be "
                          "a falsifiable, non-empty statement")
    if not pre.get("test_plan_ref"):
        raise IntakeError("[7 pre-registration] test_plan_ref required "
                          "(filter-lab / conversion plan)")
    mer = pre.get("minimum_effect_r")
    if not isinstance(mer, (int, float)) or mer < MINIMUM_EFFECT_R_FLOOR:
        raise IntakeError(f"[7 pre-registration] minimum_effect_r {mer!r} below "
                          f"the RSI2-7 floor {MINIMUM_EFFECT_R_FLOOR}")

    # -- 8 freeze + append ---------------------------------------------------------
    intake_ts = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    partition_block = {
        "discovery": {"span_refs": span_refs,
                      "registry_record_sha256s": {
                          ref: registry_by_cohort[ref]["record_sha256"]
                          for ref in span_refs}},
        "registration": {"frozen_gates": frozen_gates},
        "evaluation": evaluation,
    }
    partition_sha = hashlib.sha256(
        json.dumps(partition_block, sort_keys=True).encode("utf-8")).hexdigest()
    hypothesis_body = {"payload": payload, "novelty_id": nid,
                       "partition_sha256": partition_sha}
    hypothesis_id = hashlib.sha256(
        json.dumps(hypothesis_body, sort_keys=True).encode("utf-8")).hexdigest()[:16]
    quota_state = {
        "cycle": cycle, "total_after": total_after,
        "source_class": dict(cycles["source_class"]),
        "family": dict(cycles["family"]),
        "features": dict(cycles["features"]),
    }
    record = {"schema": BACKLOG_SCHEMA, "hypothesis_id": hypothesis_id,
              "intake_ts_utc": intake_ts, "partition_sha256": partition_sha,
              "novelty_id": nid, "quota_state_at_intake": quota_state,
              "status": "registered", "payload": payload,
              "partition_block": partition_block}
    if known is not None and known["status"] == "quarantined" and new_evidence:
        record["status"] = "registered"
        record["reask"] = {"new_evidence": new_evidence,
                           "prior_quarantine_ref": known.get("quarantine_ref")}

    store.append_jsonl(store.hypotheses_path, record)
    idx["tuples"][nid] = {"status": "registered",
                          "hypothesis_id": hypothesis_id, "tuple_ref": _tuple_ref(payload)}
    cycles["total"] = total_after
    cycles["source_class"][payload["source_class"]] = \
        cycles["source_class"].get(payload["source_class"], 0) + 1
    if family:
        cycles["family"][family] = cycles["family"].get(family, 0) + 1
    for pred in payload["tuple"]["feature_predicates"]:
        cycles["features"][pred["feature"]] = \
            cycles["features"].get(pred["feature"], 0) + 1
    store.save_index(idx)
    return record

def _check_partitions(payload: dict[str, Any], parts: dict[str, Any],
                      registry: dict[str, Any]) -> None:
    """Partition-chain checks (step 5); PartitionError (the registry
    module's loud type) is wrapped into IntakeError by the caller."""
    registry_by_cohort = {rec["cohort"]: rec for rec in registry.get("records", [])}
    discovery = parts.get("discovery") or {}
    span_refs = discovery.get("span_refs") or []
    if not span_refs:
        raise P.PartitionError("discovery span_refs empty — every hypothesis "
                               "records its discovery partition (RSI2-14)")
    for ref in span_refs:
        if ref not in registry_by_cohort:
            raise P.PartitionError(f"discovery ref {ref!r} does not resolve to "
                                   "a registry record")
    evaluation = parts.get("evaluation") or []
    if not evaluation:
        raise P.PartitionError("evaluation windows empty — untouched fresh "
                               "holdouts required (RSI2-14)")
    for ev in evaluation:
        P.check_evaluation_source(ev.get("source_class", ""))
        window = ev.get("window")
        if not window or len(window) != 2:
            raise P.PartitionError(f"evaluation window malformed: {window!r}")
        conflicts = P.evaluation_conflicts(registry, (window[0], window[1]))
        if conflicts:
            named = "; ".join(f"{c['cohort']}/{c['cell'] or 'cohort-span'} "
                              f"[{c['start']} .. {c['end']}] "
                              f"(batch {c['batch_id']})" for c in conflicts)
            raise P.PartitionError(
                f"evaluation window {window} intersects recorded discovery "
                f"span(s): {named} — evaluation data must never overlap prior "
                "mining/selection (RSI2-14; fail-loud with the overlapping span)")







def _store_or_raise(store_dir: Path) -> _Store:
    store = _Store(Path(store_dir))
    store.dir.mkdir(parents=True, exist_ok=True)
    return store


# ---------------------------------------------------------------------------
# quarantine (RSI2-14; profile.quarantined[] + calibration failures land here)
# ---------------------------------------------------------------------------
def quarantine(tuple_ref: str, reason: str, evidence_ref: str, *,
               store_dir: Path, now: datetime | None = None,
               batch_ref: str | None = None) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    if not reason or not evidence_ref:
        raise IntakeError("quarantine requires reason + evidence_ref (fail-loud, "
                          "never a silent drop)")
    store = _store_or_raise(store_dir)
    idx = store.load_index()
    nid = hashlib.sha256(tuple_ref.encode("utf-8")).hexdigest()[:16]
    record = {"schema": "ayumi-quarantine-record-v1",
              "tuple_ref": tuple_ref, "novelty_id": nid, "reason": reason,
              "evidence_ref": evidence_ref, "batch_ref": batch_ref,
              "quarantined_at_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ")}
    store.append_jsonl(store.quarantines_path, record)
    idx["tuples"][nid] = {"status": "quarantined", "tuple_ref": tuple_ref,
                          "quarantine_ref": record["quarantined_at_utc"]}
    store.save_index(idx)
    return record


def load_quarantines(store_dir: Path) -> list[dict[str, Any]]:
    return _Store(Path(store_dir)).read_jsonl(_Store(Path(store_dir)).quarantines_path)


def load_hypotheses(store_dir: Path) -> list[dict[str, Any]]:
    return _Store(Path(store_dir)).read_jsonl(_Store(Path(store_dir)).hypotheses_path)
