"""B5-2 meta-test module (RSI2-9 second half, card 22edd02c).

Per-cycle meta-test accounting for the ``ayumi-scorecard-v1`` progression
scorecard (B5-1 emitter). This module is PURE (no I/O, stdlib only) — the
scorecard block builder consumes per-hypothesis test records and returns the
``meta_test`` block.

RSI2-9 contract:

* **Equal-budget arms** — each cycle, MINED-arm and prior-source-arm
  hypotheses (RSI2-6 source classes: MINED vs ADVERSARIAL/STYLE-LENS/
  EXTERNAL/OWNER) receive matched testing budget; shortfalls are RECORDED,
  never silently uneven.
* **Survival endpoint** — a hypothesis survives when it passes its
  pre-registered floors at FIRST evaluation.
* **Decision statistic** — MINED survival rate − prior survival rate, with
  a 95% CI for the difference.
* **Re-decide trigger (retaining N=3)** — at end of cycle 3, if the CI
  UPPER bound for the difference is < 0 (MINED cannot be credibly better),
  the block flags THESIS-NOT-SUPPORTED and the approach is re-decided with
  Owner. The comparison is STRICT: upper == 0 is NOT a flag.
* Numbers are reported EVERY cycle regardless — before cycle 3 the decision
  row is an honest ``pending``; with no test records the whole block is an
  explicit ``insufficient`` (never blank).

Method (AVA ruling at dispatch, binding): RSI2-9's "exact binomial 95% CI"
for the difference of two independent binomial proportions is the
**Newcombe hybrid-score interval** (method 10 of Newcombe 1998, Statistics
in Medicine 17:873-890): Wilson score intervals (two-sided 95%, z =
1.959963984540054, no continuity correction) are computed for each
proportion and combined as

    lower = d - sqrt((p1 - l1)^2 + (u2 - p2)^2)
    upper = d + sqrt((u1 - p1)^2 + (p2 - l2)^2)

where d = p1 - p2 (MINED − prior). The ``method_note`` on the block names
the method + parameters. See tests/unit/rsi_v2/test_metatest.py for the
reference-value validation (independent algebraic derivation paths + a
statsmodels ``confint_proportions_2indep(method="newcomb")`` cross-check
recorded in the m1 evidence artifact).

Fail-loud policy: invalid records, unknown source classes, out-of-range
counts, and absent required fields raise ValueError; missing DATA (no
records / untested arms / unknown cycle ordinal) is never invented — it is
reported as explicit insufficient/pending rows with nulls, per the slice
contract.
"""

from __future__ import annotations

import math
import re
from typing import Any

#: RSI2-6 source class of the mined arm (the treatment arm).
MINED_CLASS = "MINED"
#: RSI2-6 source classes of the prior-source arm (the control arm).
PRIOR_SOURCE_CLASSES = ("ADVERSARIAL", "STYLE-LENS", "EXTERNAL", "OWNER")
#: re-decide trigger retains N=3 (RSI2-9).
N_TARGET = 3
#: two-sided 95% normal quantile: norm.ppf(0.975), 16 significant digits.
Z_95 = 1.959963984540054

METHOD_NOTE = ("Newcombe hybrid-score interval (Wilson score-based, "
               "two-sided 95%, z=1.959963984540054, no continuity "
               "correction) for the difference of two independent binomial "
               "proportions (MINED - prior source); Newcombe 1998, "
               "Statistics in Medicine 17:873-890, method 10")
SURVIVAL_NOTE = ("survival = hypothesis passes its pre-registered floors at "
                 "first evaluation (RSI2-9 survival endpoint)")
TRIGGER_NOTE = ("re-decide trigger retains N=3: THESIS-NOT-SUPPORTED iff the "
                "difference CI upper bound < 0 at end of cycle 3 (STRICT: "
                "upper == 0 is not a flag)")
ALLOCATION_NOTE = ("equal testing budget across arms (RSI2-9 matched "
                   "allocation; shortfalls recorded, never silently uneven)")


# ---------------------------------------------------------------------------
# interval machinery
# ---------------------------------------------------------------------------
def _validate_binomial(successes: int, trials: int) -> tuple[int, int]:
    if not isinstance(successes, int) or isinstance(successes, bool):
        raise ValueError(f"successes must be an int, got {successes!r}")
    if not isinstance(trials, int) or isinstance(trials, bool):
        raise ValueError(f"trials must be an int, got {trials!r}")
    if trials < 1:
        raise ValueError(
            f"trials must be >= 1 to form a proportion, got {trials}")
    if successes < 0 or successes > trials:
        raise ValueError(
            f"successes out of range: {successes} not in [0, {trials}]")
    return successes, trials


def wilson_interval(successes: int, trials: int,
                    z: float = Z_95) -> tuple[float, float]:
    """Wilson score interval for a single binomial proportion (two-sided,
    no continuity correction). Closed form: center ± halfwidth of the
    inverted score test."""
    x, n = _validate_binomial(successes, trials)
    z2 = z * z
    denom = 1.0 + z2 / n
    center = (x / n + z2 / (2 * n)) / denom
    # p(1-p)/n == x(n-x)/n^3 — the variance term of the score test
    half = (z / denom) * math.sqrt(x * (n - x) / (n ** 3) + z2 / (4 * n * n))
    return center - half, center + half


def newcombe_difference_interval(x1: int, n1: int, x2: int, n2: int,
                                 z: float = Z_95) -> tuple[float, float]:
    """Newcombe hybrid-score (method 10) interval for the difference of two
    independent binomial proportions. Arm 1 = MINED, arm 2 = prior source:
    returns (lower, upper) for p1 - p2.

    The two single-proportion Wilson intervals are combined so the interval
    for the difference has the same marginal coverage behaviour as the
    Wilson intervals it is built from (Newcombe 1998, SIM 17:873-890).
    """
    x1, n1 = _validate_binomial(x1, n1)
    x2, n2 = _validate_binomial(x2, n2)
    l1, u1 = wilson_interval(x1, n1, z)
    l2, u2 = wilson_interval(x2, n2, z)
    p1 = x1 / n1
    p2 = x2 / n2
    d = p1 - p2
    lower = d - math.sqrt((p1 - l1) ** 2 + (u2 - p2) ** 2)
    upper = d + math.sqrt((u1 - p1) ** 2 + (p2 - l2) ** 2)
    return lower, upper


# ---------------------------------------------------------------------------
# records → arm accounting
# ---------------------------------------------------------------------------
def classify_arm(source_class: Any) -> str:
    """RSI2-6 source class → arm name ('mined' | 'prior'); unknown classes
    fail loud (a silently-miscounted arm would corrupt the decision)."""
    if source_class == MINED_CLASS:
        return "mined"
    if source_class in PRIOR_SOURCE_CLASSES:
        return "prior"
    raise ValueError(
        f"unknown source_class {source_class!r} — expected MINED or one of "
        f"{list(PRIOR_SOURCE_CLASSES)} (RSI2-6)")


def _validate_record(rec: Any, seen_ids: set[str]) -> dict[str, Any]:
    if not isinstance(rec, dict):
        raise ValueError(f"meta-test record must be a dict, got {rec!r}")
    hid = rec.get("hypothesis_id")
    if not isinstance(hid, str) or not hid:
        raise ValueError(f"meta-test record needs a non-empty hypothesis_id, "
                         f"got {hid!r}")
    if hid in seen_ids:
        raise ValueError(f"duplicate hypothesis_id in meta-test records: "
                         f"{hid!r}")
    seen_ids.add(hid)
    arm = classify_arm(rec.get("source_class"))
    tested = rec.get("tested")
    if not isinstance(tested, bool):
        raise ValueError(f"record {hid!r}: 'tested' must be a bool, got "
                         f"{tested!r}")
    survived = rec.get("survived")
    if tested:
        if not isinstance(survived, bool):
            raise ValueError(
                f"record {hid!r}: tested=True requires a bool 'survived' "
                f"(the first-evaluation floor outcome), got {survived!r}")
    elif survived is not None:
        raise ValueError(
            f"record {hid!r}: tested=False requires survived=None (an "
            "untested hypothesis has no floor outcome), got "
            f"{survived!r}")
    return {"hypothesis_id": hid, "arm": arm, "tested": tested,
            "survived": survived}


def arm_summary(arm: str, records: list[dict[str, Any]]) -> dict[str, Any]:
    """Per-arm counts: hypotheses registered, tested (budget spent), survived
    (passed pre-registered floors at FIRST evaluation), survival rate."""
    rows = [r for r in records if r["arm"] == arm]
    tested = [r for r in rows if r["tested"]]
    survived = sum(1 for r in tested if r["survived"])
    return {
        "hypotheses": len(rows),
        "tested": len(tested),
        "survived": survived,
        "survival_rate": (round(survived / len(tested), 6)
                          if tested else None),
    }


def equal_budget_allocation(mined: dict[str, Any],
                            prior: dict[str, Any]) -> dict[str, Any]:
    """Matched-allocation accounting over the two arms' tested counts.

    ``matched_budget`` is the paired level (min of the two tested counts);
    when the arms are uneven the deficit arm and its unmatched count are
    RECORDED (RSI2-9: shortfalls recorded, never silently uneven).
    """
    t1, t2 = mined["tested"], prior["tested"]
    matched = min(t1, t2)
    if t1 == t2:
        return {
            "status": "matched",
            "mined_tested": t1,
            "prior_tested": t2,
            "matched_budget": matched,
            "shortfall": {
                "status": "none",
                "arm": None,
                "unmatched_hypotheses": 0,
                "note": ("arms received matched testing budget"
                         if t1 else "zero-budget cycle: no hypotheses tested"),
            },
            "note": ALLOCATION_NOTE,
        }
    deficit_arm, majority = ("mined", "prior") if t1 < t2 else ("prior", "mined")
    return {
        "status": "shortfall",
        "mined_tested": t1,
        "prior_tested": t2,
        "matched_budget": matched,
        "shortfall": {
            "status": "recorded",
            "arm": deficit_arm,
            "unmatched_hypotheses": abs(t1 - t2),
            "note": (f"RECORDED shortfall: {deficit_arm} arm received "
                     f"{abs(t1 - t2)} fewer hypothesis tests than the "
                     f"{majority} arm — budget was NOT silently uneven "
                     "(RSI2-9)"),
        },
        "note": ALLOCATION_NOTE,
    }


def decision_statistic(mined: dict[str, Any], prior: dict[str, Any],
                       z: float = Z_95) -> dict[str, Any]:
    """MINED survival rate − prior survival rate with the Newcombe hybrid-
    score 95% CI. Rows without tested hypotheses in an arm are an explicit
    insufficient (rates undefined; a CI over a zero-count arm is not a
    number we invent)."""
    if mined["tested"] == 0 and prior["tested"] == 0:
        return {
            "status": "insufficient",
            "reason": ("no hypotheses tested in either arm this cycle — "
                       "honest zero-test cycle: rates and CI undefined"),
            "difference": None,
            "ci95_lower": None,
            "ci95_upper": None,
            "note": ("MINED survival rate - prior survival rate; CI by "
                     "Newcombe hybrid-score (method_note)"),
        }
    if mined["tested"] == 0 or prior["tested"] == 0:
        empty_arm = "mined" if mined["tested"] == 0 else "prior"
        return {
            "status": "insufficient",
            "reason": (f"{empty_arm} arm tested 0 hypotheses this cycle — "
                       "difference and CI undefined (see equal_budget "
                       "shortfall row)"),
            "difference": None,
            "ci95_lower": None,
            "ci95_upper": None,
            "note": ("MINED survival rate - prior survival rate; CI by "
                     "Newcombe hybrid-score (method_note)"),
        }
    raw = newcombe_difference_interval(
        mined["survived"], mined["tested"], prior["survived"], prior["tested"],
        z)
    difference = mined["survival_rate"] - prior["survival_rate"]
    return {
        "status": "ok",
        "difference": round(difference, 6),
        "ci95_lower": round(raw[0], 6),
        "ci95_upper": round(raw[1], 6),
        "note": ("MINED survival rate - prior survival rate; CI by "
                 "Newcombe hybrid-score (method_note)"),
        "_raw_ci_upper": raw[1],
    }


def parse_cycle_number(cycle_id: str | None) -> int | None:
    """Best-effort trailing-integer parse of a cycle id.

    NOTE (conservative): production cycle ids are date-shaped
    (``2026-11-25``), whose trailing integer is NOT a cycle ordinal — the
    caller must supply the ordinal explicitly via ``cycle_number``; this
    parser exists only for integer-shaped ids (``cycle-003``)."""
    if not cycle_id:
        return None
    match = re.search(r"(\d+)$", str(cycle_id))
    return int(match.group(1)) if match else None


def thesis_decision(cycle_number: int | None,
                    statistic: dict[str, Any],
                    n_target: int = N_TARGET) -> dict[str, Any]:
    """The N=3 re-decide decision row. STRICT upper-bound comparison:
    THESIS-NOT-SUPPORTED iff ci_upper < 0 (upper == 0 → no flag)."""
    if cycle_number is None:
        return {
            "cycle_number": None,
            "n_target": n_target,
            "status": "insufficient",
            "thesis_not_supported": None,
            "reason": ("cycle sequence number not supplied — pass "
                       "cycle_number explicitly (cycle_id alone is not a "
                       "reliable cycle ordinal; production ids are "
                       "date-shaped)"),
            "rule_note": TRIGGER_NOTE,
        }
    row: dict[str, Any] = {
        "cycle_number": cycle_number,
        "n_target": n_target,
        "rule_note": TRIGGER_NOTE,
        "reason": None,
    }
    if cycle_number < n_target:
        row["status"] = "pending"
        row["thesis_not_supported"] = None
    elif cycle_number == n_target:
        if statistic.get("_raw_ci_upper") is None:
            row["status"] = "insufficient"
            row["thesis_not_supported"] = None
            row["reason"] = ("verdict cycle reached but the decision "
                             f"statistic is unavailable: "
                             f"{statistic.get('reason', 'undefined rates')}")
        else:
            # STRICT: the raw (unrounded) upper bound against 0 — rounding
            # must never manufacture or erase a kill-line verdict.
            row["status"] = "verdict"
            row["thesis_not_supported"] = statistic["_raw_ci_upper"] < 0
    else:
        row["status"] = "concluded"
        row["thesis_not_supported"] = None
        row["reason"] = (f"verdict window was cycle {n_target}; the recorded "
                         "verdict lives on the cycle-"
                         f"{n_target} scorecard (numbers still reported "
                         "every cycle)")
    return row


# ---------------------------------------------------------------------------
# scorecard block
# ---------------------------------------------------------------------------
_EMPTY_ARMS = {"mined": None, "prior": None}


def build_meta_test_block(records: list[dict[str, Any]] | None,
                          cycle_number: int | None = None,
                          n_target: int = N_TARGET) -> dict[str, Any]:
    """Build the ``meta_test`` block of the ayumi-scorecard-v1 scorecard.

    ``records`` is the cycle's per-hypothesis test register (``None`` when
    no register exists at all; ``[]`` for an honest zero-register cycle).
    Every cycle reports the block; absent data is explicit insufficient or
    pending — never blank, never invented.
    """
    if records is None:
        return {
            "status": "insufficient",
            "reason": ("no per-cycle hypothesis-test records supplied — the "
                       "per-hypothesis first-evaluation floor outcomes are "
                       "not emitted by the cycle path yet (meta_test_records "
                       "parameter; runner wiring arrives with B6; card "
                       "22edd02c)"),
            "method_note": METHOD_NOTE,
            "survival_endpoint_note": SURVIVAL_NOTE,
            "arms": {
                "mined": {"hypotheses": None, "tested": None, "survived": None,
                          "survival_rate": None},
                "prior": {"hypotheses": None, "tested": None, "survived": None,
                          "survival_rate": None},
            },
            "equal_budget": None,
            "decision_statistic": None,
            "decision": {
                "cycle_number": cycle_number,
                "n_target": n_target,
                "status": "insufficient",
                "thesis_not_supported": None,
                "reason": "no meta-test records for this cycle",
                "rule_note": TRIGGER_NOTE,
            },
        }
    seen: set[str] = set()
    validated = [_validate_record(rec, seen) for rec in records]
    mined = arm_summary("mined", validated)
    prior = arm_summary("prior", validated)
    allocation = equal_budget_allocation(mined, prior)
    statistic = decision_statistic(mined, prior)
    # the strict trigger compares the RAW (unrounded) upper bound against 0
    # — published rounding must never manufacture or erase a verdict —
    # while the published row keeps the rounded value only (the private
    # raw value is supplied to the trigger, never published).
    raw_for_trigger = statistic.pop("_raw_ci_upper", None)
    trigger_statistic = {**statistic,
                         "_raw_ci_upper": (raw_for_trigger
                                           if raw_for_trigger is not None
                                           else _raw_upper(mined, prior))}
    decision = thesis_decision(cycle_number, trigger_statistic, n_target)
    return {
        "status": "ok",
        "method_note": METHOD_NOTE,
        "survival_endpoint_note": SURVIVAL_NOTE,
        "arms": {"mined": mined, "prior": prior},
        "equal_budget": allocation,
        "decision_statistic": statistic,
        "decision": decision,
    }


def _raw_upper(mined: dict[str, Any], prior: dict[str, Any]) -> float | None:
    """Unrounded CI upper bound for the strict trigger comparison (None when
    the statistic is not computable)."""
    if not mined["tested"] or not prior["tested"]:
        return None
    return newcombe_difference_interval(
        mined["survived"], mined["tested"], prior["survived"], prior["tested"])[1]
