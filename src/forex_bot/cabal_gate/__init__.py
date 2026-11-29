"""cabal_gate — Cabal go-live gate (golden spec v1.1.0), slices S1-S4.

**S1 — dry-run evaluator + consumer check:**

* :mod:`cabal_gate.types`      — shared value types, fail-closed metric states
* :mod:`cabal_gate.evidence`   — GATE-1 evidence compiler (holdout, best-of-N,
  one named drawdown unit)
* :mod:`cabal_gate.bar`        — GATE-2 versioned bar + atomic swap
* :mod:`cabal_gate.case`       — GATE-5 one-screen case + NFR-1 legibility bound
* :mod:`cabal_gate.consumer`   — GATE-10 arming-path consumer contract
* :mod:`cabal_gate.evaluation` — the dry-run pipeline tying them together

**S2 — truth inputs + full-schema audit:**

* :mod:`cabal_gate.liveness`   — GATE-3 heartbeat liveness (stale *and* absent)
* :mod:`cabal_gate.degraded`   — GATE-8 degraded-evidence discipline
* :mod:`cabal_gate.audit`      — GATE-6 durable append-only audit store, all
  seven entry schemas defined up front, plus NFR-4 replay

**S3 — demo stage via outbox:**

* :mod:`cabal_gate.outbox`     — GATE-7's second write surface: the append-only
  demo-nomination outbox (a nomination is a record, never an order)
* :mod:`cabal_gate.demo`       — GATE-4 demo sufficiency floor, the metrics
  join, and the nominate → join → floor → audit cycle

**S4 — sign-off workflow + post-arming re-evaluation:**

* :mod:`cabal_gate.signoff`     — GATE-5 the Ava → Owner → arming ladder, with
  the live state derived from the audit record alone (NFR-4 capstone)
* :mod:`cabal_gate.cadence`     — GATE-9 the post-arming cadence engine and its
  disarm *recommendation* (never an auto-disarm)

Read-only over evidence inputs (NFR-2). The only writes anywhere in the gate are
the two GATE-7 surfaces — the audit record and the outbox. Slice 4 adds no new
write surface: both of its modules are write-free and reach the stores they are
handed, exactly as :mod:`cabal_gate.demo` does. The gate can now *authorize* a
signal to arm (S4), but it still arms nothing itself — that is the execution
modules' job, behind the GATE-10 consumer contract.
"""

from .audit import (
    ENTRY_SCHEMAS,
    SCHEMA_VERSION,
    ArmEntry,
    AuditEntry,
    AuditEntryType,
    AuditSchemaError,
    AuditStore,
    AuditStoreError,
    BlockEntry,
    EvaluateEntry,
    NominateEntry,
    ReEvaluateEntry,
    ReplayedHistory,
    SignOffEntry,
    SyncMarker,
    SyncOutcome,
    require_backup_current,
    require_healthy_store,
    restore_bar_registry,
)
from .bar import BarRegistry, RatificationError, evaluate, evaluate_evidence_against_bar
from .cadence import (
    DEGRADED_LIVE_SIGNAL,
    RECOMMENDATION_RECIPIENTS,
    CadenceStatus,
    CadenceVerdict,
    next_due_at,
    re_evaluation_cadence_seconds,
    run_re_evaluation,
)
from .case import MAX_FIELDS, MAX_RENDERED_LINES, CaseContractError, build_case
from .consumer import OutboxConsumer, validate_gate_record
from .degraded import (
    DEGRADED_RATIFICATION_FIELD,
    PROXY_FIX_CARD,
    DegradedReport,
    assess_engine_health,
    evaluate_degraded_state,
    mark_rederivation_required,
    rederivation_required,
)
from .demo import (
    DemoCycleResult,
    DemoEvidence,
    DemoFloor,
    DemoFloorReason,
    DemoFloorVerdict,
    DemoNomination,
    evaluate_demo_floor,
    join_demo_metrics,
    nominate_demo,
    run_demo_cycle,
)
from .evaluation import DryRunEvaluator, EvaluationResult
from .evidence import HoldoutViolation, assert_holdout_disjoint, compile_evidence
from .liveness import (
    HeartbeatReading,
    HeartbeatSource,
    evaluate_liveness,
    read_cron_health,
    read_ledger_mtime,
)
from .outbox import (
    OUTBOX_SCHEMA_VERSION,
    OutboxEmission,
    OutboxError,
    OutboxRecordError,
    OutboxStore,
    build_arming_authorization,
    build_demo_nomination,
)
from .signoff import (
    GATE_ACTOR,
    ArmingResult,
    AvaDecision,
    AvaReview,
    LiveState,
    SignOffResult,
    SignOffStage,
    authorize_arming,
    ava_review,
    owner_sign_off,
    record_sign_off,
    resolve_live_state,
    sign_off_ttl_seconds,
)
from .types import (
    Authorization,
    AuthorizationDecision,
    BarStatus,
    BarVersion,
    BlockReason,
    DrawdownUnit,
    EvidenceSet,
    EvidenceWindow,
    GateCase,
    GateDecision,
    GateRecord,
    Metric,
    MetricStatus,
    Outcome,
    SignalRef,
    SignalStats,
    TemporalContract,
    Trade,
    WindowPair,
)

__all__ = [
    "OUTBOX_SCHEMA_VERSION",
    "ArmEntry",
    "ArmingResult",
    "Authorization",
    "AuthorizationDecision",
    "AuditEntry",
    "AuditEntryType",
    "AuditSchemaError",
    "AuditStore",
    "AuditStoreError",
    "AvaDecision",
    "AvaReview",
    "BarRegistry",
    "BarStatus",
    "BarVersion",
    "CadenceStatus",
    "CadenceVerdict",
    "BlockEntry",
    "BlockReason",
    "CaseContractError",
    "DEGRADED_LIVE_SIGNAL",
    "DEGRADED_RATIFICATION_FIELD",
    "DegradedReport",
    "DemoCycleResult",
    "DemoEvidence",
    "DemoFloor",
    "DemoFloorReason",
    "DemoFloorVerdict",
    "DemoNomination",
    "DryRunEvaluator",
    "DrawdownUnit",
    "ENTRY_SCHEMAS",
    "EvaluateEntry",
    "EvaluationResult",
    "EvidenceSet",
    "EvidenceWindow",
    "GATE_ACTOR",
    "GateCase",
    "GateDecision",
    "GateRecord",
    "HeartbeatReading",
    "HeartbeatSource",
    "HoldoutViolation",
    "LiveState",
    "MAX_FIELDS",
    "MAX_RENDERED_LINES",
    "Metric",
    "MetricStatus",
    "NominateEntry",
    "OutboxConsumer",
    "Outcome",
    "OutboxEmission",
    "OutboxError",
    "OutboxRecordError",
    "OutboxStore",
    "PROXY_FIX_CARD",
    "RECOMMENDATION_RECIPIENTS",
    "RatificationError",
    "ReEvaluateEntry",
    "ReplayedHistory",
    "SCHEMA_VERSION",
    "SignalRef",
    "SignalStats",
    "SignOffEntry",
    "SignOffResult",
    "SignOffStage",
    "SyncMarker",
    "SyncOutcome",
    "TemporalContract",
    "Trade",
    "WindowPair",
    "assess_engine_health",
    "assert_holdout_disjoint",
    "authorize_arming",
    "ava_review",
    "build_arming_authorization",
    "build_case",
    "build_demo_nomination",
    "compile_evidence",
    "owner_sign_off",
    "evaluate",
    "evaluate_demo_floor",
    "evaluate_degraded_state",
    "evaluate_evidence_against_bar",
    "evaluate_liveness",
    "join_demo_metrics",
    "mark_rederivation_required",
    "nominate_demo",
    "next_due_at",
    "read_cron_health",
    "read_ledger_mtime",
    "re_evaluation_cadence_seconds",
    "record_sign_off",
    "rederivation_required",
    "require_backup_current",
    "require_healthy_store",
    "resolve_live_state",
    "restore_bar_registry",
    "run_demo_cycle",
    "run_re_evaluation",
    "sign_off_ttl_seconds",
    "validate_gate_record",
]
