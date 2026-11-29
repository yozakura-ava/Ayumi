"""B5-2 meta-test unit tests (RSI2-9 second half, card 22edd02c).

CI reference-value validation (AC1) uses THREE independent anchors:

1. **Independent algebraic derivation** — the test re-derives Wilson bounds
   via the quadratic roots of the score equation (a different algebraic
   arrangement than metatest.wilson_interval's center±halfwidth form) and
   combines them per Newcombe method 10; agreement asserted at 1e-12.
2. **Frozen full-precision reference constants** for Newcombe 1998 sample
   datasets (Statistics in Medicine 17:873-890), cross-validated against
   statsmodels 0.15.0 ``confint_proportions_2indep(method="newcomb")`` —
   agreement recorded at 1e-12 in the m1 evidence artifact
   (data/bqes2/22edd02c-.../m1-evidence.txt).
3. **Printed-precision anchors** — the paper's tables print 4 decimal
   places, so the printed-value round-trip is asserted at the published
   precision (a literal 1e-6 comparison against PRINTED constants is not
   physically satisfiable — flagged in the build handoff, card comment).

THESIS-NOT-SUPPORTED trigger boundary (AC2): CI upper < 0 flags, == 0 does
NOT (STRICT), > 0 does not — tested at the N=3 boundary, plus
before/after-window rows.
"""

import math
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "scripts"))

from rsi_v2 import metatest as MT  # noqa: E402


# ---------------------------------------------------------------------------
# independent derivation path #1: Wilson via quadratic roots of the score eq.
# ---------------------------------------------------------------------------
def _wilson_quadratic(x: int, n: int, z: float = MT.Z_95):
    """Wilson interval as the roots of (p_hat - p)^2 = z^2 * p(1-p)/n —
    the inverted one-sample score test (different algebraic arrangement
    than metatest.wilson_interval's center±halfwidth closed form).
    Coefficients after multiplying through by n:
    (n + z^2) p^2 - (2x + z^2) p + x^2/n = 0."""
    z2 = z * z
    A = n + z2
    B = -(2.0 * x + z2)
    C = x * x / n
    disc = math.sqrt(B * B - 4.0 * A * C)
    return ((-B - disc) / (2.0 * A), (-B + disc) / (2.0 * A))


def _newcombe_independent(x1, n1, x2, n2, z=MT.Z_95):
    l1, u1 = _wilson_quadratic(x1, n1, z)
    l2, u2 = _wilson_quadratic(x2, n2, z)
    d = x1 / n1 - x2 / n2
    lo = d - math.sqrt((x1 / n1 - l1) ** 2 + (u2 - x2 / n2) ** 2)
    hi = d + math.sqrt((u1 - x1 / n1) ** 2 + (x2 / n2 - l2) ** 2)
    return lo, hi


#: Newcombe (1998) sample datasets (SIM 17:873-890) with full-precision
#: reference intervals — computed by THIS module's independent-arrangement
#: twin and cross-validated against statsmodels 0.15.0
#: confint_proportions_2indep(method="newcomb") at 1e-12 (m1 evidence).
NEWCOMBE_REFERENCE = {
    (56, 70, 48, 80): (0.05243147240236498, 0.33387265403690614),
    (9, 10, 3, 10): (0.1705227239345029, 0.809017973535488),
    (6, 7, 2, 7): (0.05822792748231209, 0.8062496375242278),
    (5, 56, 0, 29): (-0.038137147903536936, 0.19256001385511165),
    (10, 10, 0, 10): (0.6075093504305242, 1.0),
    (0, 10, 0, 20): (-0.16112515805281938, 0.27753279986288926),
    (45, 50, 30, 40): (-0.006835347303495304, 0.31211303314543726),
}


# ---------------------------------------------------------------------------
# Wilson single-proportion intervals
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("x,n", [(56, 70), (48, 80), (9, 10), (5, 56),
                                 (0, 10), (10, 10), (1, 3), (2, 7), (121, 130)])
def test_wilson_matches_independent_quadratic_derivation(x, n):
    lo, hi = MT.wilson_interval(x, n)
    qlo, qhi = _wilson_quadratic(x, n)
    assert abs(lo - qlo) <= 1e-12
    assert abs(hi - qhi) <= 1e-12
    assert lo >= -1e-12 and hi <= 1.0 + 1e-12  # Wilson bounds live in [0,1]
    assert lo <= hi


def test_wilson_published_reference_values():
    # Wilson 95% for 56/70 — full-precision constant validated against
    # statsmodels proportion_confint(method="wilson") (m1 evidence).
    lo, hi = MT.wilson_interval(56, 70)
    assert lo == pytest.approx(0.6918335550374695, abs=1e-12)
    assert hi == pytest.approx(0.8769526075163705, abs=1e-12)
    # degenerate x=n: upper bound is 1 up to float noise (algebraic identity)
    assert MT.wilson_interval(10, 10)[1] == pytest.approx(1.0, abs=1e-12)
    assert MT.wilson_interval(0, 10)[0] == 0.0


def test_wilson_rejects_invalid_counts():
    with pytest.raises(ValueError, match="trials must be >= 1"):
        MT.wilson_interval(0, 0)
    with pytest.raises(ValueError, match="out of range"):
        MT.wilson_interval(3, 2)
    with pytest.raises(ValueError, match="out of range"):
        MT.wilson_interval(-1, 10)


# ---------------------------------------------------------------------------
# Newcombe hybrid-score difference interval (AC1)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("key", sorted(NEWCOMBE_REFERENCE))
def test_newcombe_matches_independent_derivation(key):
    x1, n1, x2, n2 = key
    lo, hi = MT.newcombe_difference_interval(x1, n1, x2, n2)
    ilo, ihi = _newcombe_independent(x1, n1, x2, n2)
    assert abs(lo - ilo) <= 1e-12
    assert abs(hi - ihi) <= 1e-12
    assert lo <= (x1 / n1 - x2 / n2) <= hi  # point estimate inside


def test_newcombe_reference_constants_full_precision():
    """AC1: the paper's sample datasets against the frozen full-precision
    constants (provenance in the module test docstring)."""
    for (x1, n1, x2, n2), (lo, hi) in NEWCOMBE_REFERENCE.items():
        got = MT.newcombe_difference_interval(x1, n1, x2, n2)
        assert got[0] == pytest.approx(lo, abs=1e-9), (x1, n1, x2, n2)
        assert got[1] == pytest.approx(hi, abs=1e-9), (x1, n1, x2, n2)


def test_newcombe_printed_precision_anchors():
    """Printed-precision round-trip for the paper's worked dataset
    (56/70 vs 48/80, Table II method 10): 0.0524 to 0.3339 at the 4dp
    precision the journal printed."""
    lo, hi = MT.newcombe_difference_interval(56, 70, 48, 80)
    assert round(lo, 4) == 0.0524
    assert round(hi, 4) == 0.3339


def test_newcombe_degenerate_boundary_rows():
    # 10/10 vs 0/10: upper pinned at 1 up to float noise
    lo, hi = MT.newcombe_difference_interval(10, 10, 0, 10)
    assert hi == pytest.approx(1.0, abs=1e-12)
    assert lo == pytest.approx(0.6075093504305242, abs=1e-12)
    # 0/x arms still produce a finite interval (no division blowups)
    lo, hi = MT.newcombe_difference_interval(0, 10, 0, 20)
    assert lo == pytest.approx(-0.16112515805281938, abs=1e-12)
    assert hi == pytest.approx(0.27753279986288926, abs=1e-12)


def test_newcombe_rejects_invalid_counts():
    with pytest.raises(ValueError):
        MT.newcombe_difference_interval(1, 0, 1, 10)
    with pytest.raises(ValueError):
        MT.newcombe_difference_interval(2, 1, 1, 10)


def test_newcombe_custom_z_narrows_interval():
    z90 = 1.6448536269514722  # norm.ppf(0.95)
    lo95, hi95 = MT.newcombe_difference_interval(56, 70, 48, 80)
    lo90, hi90 = MT.newcombe_difference_interval(56, 70, 48, 80, z=z90)
    assert lo90 >= lo95 and hi90 <= hi95


# ---------------------------------------------------------------------------
# arm classification + per-arm summaries
# ---------------------------------------------------------------------------
def test_classify_arm_rsi2_6_source_classes():
    assert MT.classify_arm("MINED") == "mined"
    for cls in ("ADVERSARIAL", "STYLE-LENS", "EXTERNAL", "OWNER"):
        assert MT.classify_arm(cls) == "prior"
    with pytest.raises(ValueError, match="unknown source_class"):
        MT.classify_arm("MINING")  # near-miss must fail loud
    with pytest.raises(ValueError, match="unknown source_class"):
        MT.classify_arm(None)


def _rec(hid, source, tested, survived):
    return {"hypothesis_id": hid, "source_class": source,
            "tested": tested, "survived": survived}


def test_record_validation_fail_loud():
    seen: set = set()
    with pytest.raises(ValueError, match="hypothesis_id"):
        MT._validate_record({"source_class": "MINED", "tested": True,
                             "survived": True}, seen)
    with pytest.raises(ValueError, match="duplicate"):
        MT._validate_record(_rec("h1", "MINED", True, True), {"h1"})
    with pytest.raises(ValueError, match="'tested' must be a bool"):
        MT._validate_record(_rec("h2", "MINED", 1, True), set())
    with pytest.raises(ValueError, match="tested=True requires"):
        MT._validate_record(_rec("h3", "MINED", True, None), set())
    with pytest.raises(ValueError, match="tested=False requires"):
        MT._validate_record(_rec("h4", "MINED", False, True), set())


def test_arm_summary_counts_and_rate():
    records = [
        _rec("h1", "MINED", True, True),
        _rec("h2", "MINED", True, False),
        _rec("h3", "MINED", False, None),  # registered, untested
        _rec("h4", "ADVERSARIAL", True, True),
        _rec("h5", "OWNER", True, True),
    ]
    mined = MT.arm_summary("mined", [MT._validate_record(r, set())
                                     for r in records])
    assert mined == {"hypotheses": 3, "tested": 2, "survived": 1,
                     "survival_rate": 0.5}
    prior = MT.arm_summary("prior", [MT._validate_record(r, set())
                                     for r in records])
    assert prior == {"hypotheses": 2, "tested": 2, "survived": 2,
                     "survival_rate": 1.0}
    assert MT.arm_summary("mined", [])["tested"] == 0
    assert MT.arm_summary("mined", [])["survival_rate"] is None


# ---------------------------------------------------------------------------
# equal-budget allocation (AC3: shortfalls recorded, never silent)
# ---------------------------------------------------------------------------
def test_equal_budget_matched():
    mined = {"tested": 3, "hypotheses": 3, "survived": 2}
    prior = {"tested": 3, "hypotheses": 4, "survived": 2}
    alloc = MT.equal_budget_allocation(mined, prior)
    assert alloc["status"] == "matched"
    assert alloc["matched_budget"] == 3
    assert alloc["shortfall"]["status"] == "none"


def test_equal_budget_shortfall_recorded_not_silent():
    mined = {"tested": 3, "hypotheses": 3, "survived": 2}
    prior = {"tested": 5, "hypotheses": 5, "survived": 3}
    alloc = MT.equal_budget_allocation(mined, prior)
    assert alloc["status"] == "shortfall"
    assert alloc["matched_budget"] == 3
    assert alloc["mined_tested"] == 3 and alloc["prior_tested"] == 5
    assert alloc["shortfall"]["status"] == "recorded"
    assert alloc["shortfall"]["arm"] == "mined"
    assert alloc["shortfall"]["unmatched_hypotheses"] == 2
    assert "RECORDED shortfall" in alloc["shortfall"]["note"]
    assert "NOT silently uneven" in alloc["shortfall"]["note"]


def test_equal_budget_shortfall_other_arm_and_zero_cycle():
    mined = {"tested": 4, "hypotheses": 4, "survived": 1}
    prior = {"tested": 1, "hypotheses": 2, "survived": 0}
    alloc = MT.equal_budget_allocation(mined, prior)
    assert alloc["shortfall"]["arm"] == "prior"
    assert alloc["shortfall"]["unmatched_hypotheses"] == 3
    zero = MT.equal_budget_allocation({"tested": 0}, {"tested": 0})
    assert zero["status"] == "matched" and zero["matched_budget"] == 0
    assert "zero-budget" in zero["shortfall"]["note"]


# ---------------------------------------------------------------------------
# decision statistic
# ---------------------------------------------------------------------------
def test_decision_statistic_difference_and_ci():
    mined = {"tested": 4, "survived": 2, "survival_rate": 0.5}
    prior = {"tested": 5, "survived": 3, "survival_rate": 0.6}
    stat = MT.decision_statistic(mined, prior)
    assert stat["status"] == "ok"
    assert stat["difference"] == round(0.5 - 0.6, 6)
    lo, hi = MT.newcombe_difference_interval(2, 4, 3, 5)
    assert stat["ci95_lower"] == round(lo, 6)
    assert stat["ci95_upper"] == round(hi, 6)
    assert stat["ci95_lower"] <= stat["difference"] <= stat["ci95_upper"]
    # the raw upper (trigger input) must agree with the published rounding
    raw = MT._raw_upper(mined, prior)
    assert stat["ci95_upper"] == round(raw, 6)


def test_decision_statistic_insufficient_when_an_arm_untested():
    zero = {"tested": 0, "survived": 0, "survival_rate": None}
    some = {"tested": 3, "survived": 1, "survival_rate": 1 / 3}
    both = MT.decision_statistic(zero, dict(zero))
    assert both["status"] == "insufficient"
    assert "zero-test" in both["reason"]
    one = MT.decision_statistic(some, dict(zero))
    assert one["status"] == "insufficient"
    assert "prior" in one["reason"]  # names the empty arm


# ---------------------------------------------------------------------------
# THESIS-NOT-SUPPORTED trigger (AC2: strict boundary at N=3)
# ---------------------------------------------------------------------------
def _stat(raw_upper):
    return {"status": "ok", "_raw_ci_upper": raw_upper}


def test_trigger_cycle3_boundary_strict():
    assert MT.thesis_decision(3, _stat(-0.01))["thesis_not_supported"] is True
    # STRICT: upper == 0 is NOT a flag
    assert MT.thesis_decision(3, _stat(0.0))["thesis_not_supported"] is False
    assert MT.thesis_decision(3, _stat(0.01))["thesis_not_supported"] is False


def test_trigger_window_rows():
    pending = MT.thesis_decision(2, _stat(-0.5))
    assert pending["status"] == "pending"
    assert pending["thesis_not_supported"] is None
    concluded = MT.thesis_decision(4, _stat(-0.5))
    assert concluded["status"] == "concluded"
    assert concluded["thesis_not_supported"] is None
    assert "verdict window was cycle 3" in concluded["reason"]


def test_trigger_requires_cycle_ordinal_and_statistic():
    missing = MT.thesis_decision(None, _stat(-0.5))
    assert missing["status"] == "insufficient"
    assert "cycle_number" in missing["reason"]
    # verdict cycle with no computable statistic → honest insufficient
    nostat = MT.thesis_decision(3, {"status": "insufficient",
                                    "_raw_ci_upper": None,
                                    "reason": "zero-test cycle"})
    assert nostat["status"] == "insufficient"
    assert "unavailable" in nostat["reason"]


def test_parse_cycle_number_integer_ids_only():
    assert MT.parse_cycle_number("cycle-003") == 3
    assert MT.parse_cycle_number("c1") == 1
    assert MT.parse_cycle_number("no-digits") is None
    assert MT.parse_cycle_number(None) is None
    # date-shaped production ids parse to a MEANINGLESS trailing integer —
    # the caller must supply the ordinal explicitly (conservative note in
    # parse_cycle_number's docstring); this assertion documents the trap.
    assert MT.parse_cycle_number("2026-11-25") == 25


# ---------------------------------------------------------------------------
# block builder: every-cycle honest reporting
# ---------------------------------------------------------------------------
def _register():
    return [
        _rec("h-mined-1", "MINED", True, True),
        _rec("h-mined-2", "MINED", True, True),
        _rec("h-mined-3", "MINED", True, False),
        _rec("h-adv-1", "ADVERSARIAL", True, True),
        _rec("h-style-1", "STYLE-LENS", True, False),
        _rec("h-ext-1", "EXTERNAL", False, None),
        _rec("h-own-1", "OWNER", True, True),
    ]


def test_block_insufficient_without_records():
    block = MT.build_meta_test_block(None, cycle_number=2)
    assert block["status"] == "insufficient"
    assert "22edd02c" in block["reason"]
    assert "Newcombe hybrid-score" in block["method_note"]
    assert block["arms"]["mined"]["tested"] is None
    assert block["equal_budget"] is None
    assert block["decision_statistic"] is None
    assert block["decision"]["status"] == "insufficient"
    assert block["decision"]["thesis_not_supported"] is None


def test_block_empty_register_is_honest_zero_cycle():
    block = MT.build_meta_test_block([], cycle_number=2)
    assert block["status"] == "ok"
    assert block["arms"]["mined"]["hypotheses"] == 0
    assert block["arms"]["prior"]["tested"] == 0
    assert block["equal_budget"]["status"] == "matched"
    assert "zero-budget" in block["equal_budget"]["shortfall"]["note"]
    assert block["decision_statistic"]["status"] == "insufficient"
    assert block["decision"]["status"] == "pending"


def test_block_full_accounting_before_verdict_window():
    block = MT.build_meta_test_block(_register(), cycle_number=2)
    assert block["status"] == "ok"
    mined, prior = block["arms"]["mined"], block["arms"]["prior"]
    assert (mined["hypotheses"], mined["tested"], mined["survived"]) == (3, 3, 2)
    assert prior["tested"] == 3 and prior["survival_rate"] == round(2 / 3, 6)
    assert block["equal_budget"]["status"] == "matched"
    assert block["decision_statistic"]["status"] == "ok"
    assert block["decision_statistic"]["difference"] == 0.0
    assert block["decision"]["cycle_number"] == 2
    assert block["decision"]["status"] == "pending"
    assert block["decision"]["thesis_not_supported"] is None


def test_block_records_shortfall_explicitly():
    records = [
        _rec("m1", "MINED", True, True),
        _rec("m2", "MINED", True, False),
        _rec("p1", "ADVERSARIAL", True, True),
        _rec("p2", "STYLE-LENS", True, True),
        _rec("p3", "EXTERNAL", True, False),
        _rec("p4", "OWNER", True, True),
    ]
    block = MT.build_meta_test_block(records, cycle_number=1)
    assert block["equal_budget"]["status"] == "shortfall"
    assert block["equal_budget"]["shortfall"]["arm"] == "mined"
    assert block["equal_budget"]["shortfall"]["unmatched_hypotheses"] == 2
    assert "RECORDED shortfall" in block["equal_budget"]["shortfall"]["note"]
    # numbers still reported every cycle despite the shortfall (RSI2-9)
    assert block["decision_statistic"]["status"] == "ok"
    assert block["decision"]["status"] == "pending"


def test_block_verdict_at_cycle3_kill_line():
    # mined arm: 0/10 survive; prior arm: 10/10 survive → upper < 0 → flag
    records = ([_rec(f"m{i}", "MINED", True, False) for i in range(10)]
               + [_rec(f"p{i}", "OWNER", True, True) for i in range(10)])
    block = MT.build_meta_test_block(records, cycle_number=3)
    assert block["decision"]["status"] == "verdict"
    assert block["decision"]["thesis_not_supported"] is True
    assert block["decision_statistic"]["ci95_upper"] < 0
    assert block["decision_statistic"]["difference"] == -1.0


def test_block_verdict_at_cycle3_survives():
    # mined arm: 10/10 survive; prior arm: 0/10 → upper = 1.0 → no flag
    records = ([_rec(f"m{i}", "MINED", True, True) for i in range(10)]
               + [_rec(f"p{i}", "OWNER", True, False) for i in range(10)])
    block = MT.build_meta_test_block(records, cycle_number=3)
    assert block["decision"]["status"] == "verdict"
    assert block["decision"]["thesis_not_supported"] is False


def test_block_verdict_cycle_with_zero_tests_is_insufficient():
    records = ([_rec(f"m{i}", "MINED", False, None) for i in range(3)]
               + [_rec(f"p{i}", "OWNER", False, None) for i in range(3)])
    block = MT.build_meta_test_block(records, cycle_number=3)
    assert block["decision_statistic"]["status"] == "insufficient"
    assert block["decision"]["status"] == "insufficient"
    assert block["decision"]["thesis_not_supported"] is None


def test_block_duplicate_ids_and_unknown_class_fail_loud():
    dup = [_rec("h1", "MINED", True, True), _rec("h1", "MINED", True, False)]
    with pytest.raises(ValueError, match="duplicate hypothesis_id"):
        MT.build_meta_test_block(dup, cycle_number=1)
    bad = [_rec("h1", "MINEDISH", True, True)]
    with pytest.raises(ValueError, match="unknown source_class"):
        MT.build_meta_test_block(bad, cycle_number=1)


def test_block_cycle_ordinal_missing_is_explicit():
    block = MT.build_meta_test_block(_register(), cycle_number=None)
    assert block["status"] == "ok"  # numbers still reported
    assert block["decision"]["status"] == "insufficient"
    assert "cycle sequence number not supplied" in block["decision"]["reason"]


def test_block_publishes_no_private_raw_ci_key():
    """The raw (unrounded) CI upper is the trigger's private input — the
    published decision_statistic carries rounded values only (regression:
    smoke demo leaked _raw_ci_upper into the artifact once)."""
    block = MT.build_meta_test_block(_register(), cycle_number=2)
    assert "_raw_ci_upper" not in block["decision_statistic"]
    raw = MT._raw_upper(block["arms"]["mined"], block["arms"]["prior"])
    assert block["decision_statistic"]["ci95_upper"] == round(raw, 6)
