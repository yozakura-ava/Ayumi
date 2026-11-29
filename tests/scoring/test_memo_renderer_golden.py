"""Slice I4a acceptance tests — verdict memo renderer golden files (§7.3).

Normative source: docs/specs/confidence-unification-scoring-abstraction.md
§7.3 (verdict memo contract, :578-611), §5.1 (NOT_APPLICABLE sentinel
discipline), §8 M2 (legacy row is a first-class state), §9 I4a (:662).

The golden memos are pinned inline as byte-exact strings (the card's
allowed_files excludes fixture files; embedded goldens keep the whole
surface inside the manifest).  Rendering is deterministic — row order
preserved, fixed ``.4g`` float precision — so ``==`` is a byte-parity
check.

Tests write only to pytest ``tmp_path`` — never to ``data/`` or any
absolute workspace path.
"""

from __future__ import annotations

from scoring.memo_renderer import LEGACY_BANNER, render_verdict_memo
from scoring.unified_score import NOT_APPLICABLE

# ── Shared row fixtures (§7.2 column names) ────────────────────────────────

FULL_ROW = {
    "strategy_id": "killzone_momentum",
    "timeframe": "M5",
    "validity_schema_version": "1.0",
    "signal_final_score_last": 0.71,
    "signal_final_score_mean_unblocked": 0.68,
    "signal_blocked_last": False,
    "signal_gates_failed_last": ["g4_middle_peak_ema"],
    "signal_block_rate": 0.12,
    "n_signals_scored": 41,
    "n_missing_signal": 3,
    "meta_probability_mean": 0.63,
    "meta_probability_p10": 0.51,
    "meta_brier_score": 0.218,
    "meta_n_trades_scored": 214,
    "primary_confidence_mean": 0.59,
    "n_missing_meta": 0,
    "pbo_value": 0.21,
    "pbo_ci_lower": 0.14,
    "pbo_ci_upper": 0.29,
    "pbo_tier": "PROMOTE",
    "validity_source": "cscv",
    "verdict_eligible": True,
}

NA_ROW = {
    "strategy_id": "ttc_xauusd",
    "timeframe": "H1",
    "validity_schema_version": "1.0",
    "signal_final_score_last": 0.42,
    "signal_final_score_mean_unblocked": 0.40,
    "signal_blocked_last": False,
    "signal_gates_failed_last": [],
    "signal_block_rate": 0.0,
    "n_signals_scored": 12,
    "n_missing_signal": 0,
    "meta_probability_mean": None,
    "meta_probability_p10": None,
    "meta_brier_score": None,
    "meta_n_trades_scored": 0,
    "primary_confidence_mean": None,
    "n_missing_meta": 0,
    "pbo_value": None,
    "pbo_ci_lower": None,
    "pbo_ci_upper": None,
    "pbo_tier": NOT_APPLICABLE,
    "validity_source": NOT_APPLICABLE,
    "verdict_eligible": False,
}

LEGACY_ROW = {
    "strategy_id": "srmr_plus",
    "timeframe": "M30",
    "validity_schema_version": "0",
    "verdict_eligible": False,
}

# ── Golden memos ───────────────────────────────────────────────────────────

GOLDEN_FULL = """## Signal-time confidence (src/forex_bot/confidence/engine.py)
| strategy | tf | final_last | mean_unblocked | blocked | gates_failed | block_rate | n | n_missing |
|---|---|---|---|---|---|---|---|---|
| killzone_momentum | M5 | 0.71 | 0.68 | false | g4_middle_peak_ema | 0.12 | 41 | 3 |

## ML meta-confidence (src/forex_bot/factory/meta_labeling.py)
| strategy | tf | P(win) mean | p10 | Brier | n_trades | primary_conf | n_missing |
|---|---|---|---|---|---|---|---|
| killzone_momentum | M5 | 0.63 | 0.51 | 0.218 | 214 | 0.59 | 0 |

## Backtest validity (srf/pbo.py · backtest/cpcv.py)
| strategy | tf | PBO | CI | tier (Q2) | source |
|---|---|---|---|---|---|
| killzone_momentum | M5 | 0.21 | [0.14, 0.29] | PROMOTE | cscv |

Tier thresholds (Q2): promote <0.30 / conditional 0.30–0.50 / reject ≥0.50
"""

GOLDEN_NOT_APPLICABLE = """## Signal-time confidence (src/forex_bot/confidence/engine.py)
| strategy | tf | final_last | mean_unblocked | blocked | gates_failed | block_rate | n | n_missing |
|---|---|---|---|---|---|---|---|---|
| ttc_xauusd | H1 | 0.42 | 0.4 | false | — | 0 | 12 | 0 |

## ML meta-confidence (src/forex_bot/factory/meta_labeling.py)
| strategy | tf | P(win) mean | p10 | Brier | n_trades | primary_conf | n_missing |
|---|---|---|---|---|---|---|---|
| ttc_xauusd | H1 | — | — | — | 0 | — | 0 |

## Backtest validity (srf/pbo.py · backtest/cpcv.py)
| strategy | tf | PBO | CI | tier (Q2) | source |
|---|---|---|---|---|---|
| ttc_xauusd | H1 | — | — | NOT_APPLICABLE | NOT_APPLICABLE |

Tier thresholds (Q2): promote <0.30 / conditional 0.30–0.50 / reject ≥0.50

## Eligibility

- ttc_xauusd / H1 — verdict_eligible=false, blocked by: meta,validity
"""

GOLDEN_LEGACY = f"""{LEGACY_BANNER}

## Signal-time confidence (src/forex_bot/confidence/engine.py)
| strategy | tf | final_last | mean_unblocked | blocked | gates_failed | block_rate | n | n_missing |
|---|---|---|---|---|---|---|---|---|
| srmr_plus | M30 | NOT_APPLICABLE | NOT_APPLICABLE | NOT_APPLICABLE | NOT_APPLICABLE | NOT_APPLICABLE | NOT_APPLICABLE | NOT_APPLICABLE |

## ML meta-confidence (src/forex_bot/factory/meta_labeling.py)
| strategy | tf | P(win) mean | p10 | Brier | n_trades | primary_conf | n_missing |
|---|---|---|---|---|---|---|---|
| srmr_plus | M30 | NOT_APPLICABLE | NOT_APPLICABLE | NOT_APPLICABLE | NOT_APPLICABLE | NOT_APPLICABLE | NOT_APPLICABLE |

## Backtest validity (srf/pbo.py · backtest/cpcv.py)
| strategy | tf | PBO | CI | tier (Q2) | source |
|---|---|---|---|---|---|
| srmr_plus | M30 | NOT_APPLICABLE | — | NOT_APPLICABLE | NOT_APPLICABLE |

Tier thresholds (Q2): promote <0.30 / conditional 0.30–0.50 / reject ≥0.50

## Eligibility

- srmr_plus / M30 — verdict_eligible=false, blocked by: pre-schema (no axes measured)
"""


class TestGoldenByteParity:
    """AC: the renderer reproduces the §7.3 memos byte-for-byte."""

    def test_golden_full_row(self):
        assert render_verdict_memo([FULL_ROW]) == GOLDEN_FULL

    def test_golden_not_applicable_row(self):
        assert render_verdict_memo([NA_ROW]) == GOLDEN_NOT_APPLICABLE

    def test_golden_legacy_row(self):
        assert render_verdict_memo([LEGACY_ROW]) == GOLDEN_LEGACY

    def test_golden_mixed_rows_deterministic(self):
        """Mixed memo keeps row order; repeated renders are identical."""
        first = render_verdict_memo([LEGACY_ROW, FULL_ROW, NA_ROW])
        second = render_verdict_memo([LEGACY_ROW, FULL_ROW, NA_ROW])
        assert first == second
        assert first.index(LEGACY_BANNER) == 0
        # Row order preserved within every block.
        assert first.index("| srmr_plus") < first.index("| killzone_momentum") < first.index("| ttc_xauusd")


class TestSentinelDiscipline:
    """§5.1 / §7.3 mandatory rules, asserted independently of the goldens."""

    def test_not_applicable_prints_literally(self):
        memo = render_verdict_memo([NA_ROW])
        assert "NOT_APPLICABLE" in memo
        for banned_sentinel in ("N/A", "n/a"):
            assert banned_sentinel not in memo

    def test_not_applicable_is_never_hidden(self):
        memo = render_verdict_memo([NA_ROW])
        validity_row = next(
            line
            for line in memo.splitlines()
            if line.endswith("| NOT_APPLICABLE | NOT_APPLICABLE |")
        )
        assert validity_row.startswith("| ttc_xauusd | H1 |")
        cells = validity_row.split("|")
        assert cells[-3].strip() == "NOT_APPLICABLE"  # tier cell
        assert cells[-2].strip() == "NOT_APPLICABLE"  # source cell

    def test_missing_value_prints_em_dash_not_sentinel(self):
        """``None`` is absent data (—), NOT_APPLICABLE is the sentinel — distinct."""
        memo = render_verdict_memo([NA_ROW])
        meta_row = next(line for line in memo.splitlines() if line.startswith("| ttc_xauusd | H1 | — "))
        assert "| — |" in meta_row  # meta means are absent, not NOT_APPLICABLE

    def test_legacy_banner_verbatim_and_first_line(self):
        memo = render_verdict_memo([LEGACY_ROW])
        assert memo.splitlines()[0] == (
            "LEGACY SCORECARD - confidence axes absent, values shown as "
            "NOT_APPLICABLE because this row predates the unified schema."
        )

    def test_no_banner_when_all_rows_current(self):
        memo = render_verdict_memo([FULL_ROW])
        assert "LEGACY SCORECARD" not in memo

    def test_tier_thresholds_stated_inline(self):
        memo = render_verdict_memo([FULL_ROW])
        assert (
            "Tier thresholds (Q2): promote <0.30 / conditional 0.30–0.50 / reject ≥0.50"
            in memo
        )

    def test_three_separate_blocks_never_merged(self):
        memo = render_verdict_memo([FULL_ROW])
        assert memo.count("## ") >= 3
        assert "## Signal-time confidence" in memo
        assert "## ML meta-confidence" in memo
        assert "## Backtest validity" in memo
        assert "## Confidence" not in memo


class TestNamedRules:
    """§7.3: REJECT cells named; verdict_eligible=false names the axis."""

    REJECT_ROW = {
        **FULL_ROW,
        "strategy_id": "overfit_one",
        "pbo_value": 0.55,
        "pbo_ci_lower": 0.48,
        "pbo_ci_upper": 0.63,
        "pbo_tier": "REJECT",
        "verdict_eligible": False,
    }

    def test_reject_cell_named_in_rejection_list(self):
        memo = render_verdict_memo([self.REJECT_ROW])
        assert "| REJECT |" in memo  # printed in the validity block
        assert "- overfit_one / M5 — REJECT (PBO 0.55)" in memo  # named in the list

    def test_eligibility_names_blocking_axes(self):
        memo = render_verdict_memo([self.REJECT_ROW])
        assert "blocked by: validity" in memo

    def test_conditional_tier_not_in_rejection_list(self):
        row = {**self.REJECT_ROW, "pbo_tier": "CONDITIONAL", "pbo_value": 0.35}
        memo = render_verdict_memo([row])
        assert "## Rejection list" not in memo
        assert "| CONDITIONAL |" in memo

    def test_legacy_row_names_no_invented_axes(self):
        """M6: a legacy eligible=false row invents no axis blockers."""
        memo = render_verdict_memo([LEGACY_ROW])
        assert "blocked by: signal" not in memo
        assert "blocked by: meta" not in memo
        assert "blocked by: none" not in memo  # the absence is named, not blanked


class TestImportDiscipline:
    """§4.1: the renderer imports only scoring.unified_score — no producers."""

    def test_no_producer_imports(self):
        import scoring.memo_renderer as mod

        source = open(mod.__file__).read()
        for banned in ("tournament", "backtest", "srf", "factory", "validation_runner"):
            assert f"import {banned}" not in source
            assert f"from {banned}" not in source
