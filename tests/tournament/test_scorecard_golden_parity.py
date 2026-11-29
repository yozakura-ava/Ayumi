"""Slice I2 golden-parity test — byte-parity against the PRE-I2 scorecard output.

Card c01c9d27 (confidence engine slice I2, Tomoe council top-risk item).
The two embedded fixtures below were captured from the merge base —
GOLDEN_CAPTURE_COMMIT — BEFORE the I2 schema delta, by running the exact
builders in this file (synthetic DuckDB + TournamentHarness over all 20
registered ids; ranked_scorecard_from_selection_set for the meta["ranking"]
surface) and rendering with :func:`tournament.scorecard.render_scorecard_json`.
Capture was verified byte-identical across two separate interpreter runs
(PYTHONHASHSEED=0 vs 12345), so the fixture is process-deterministic.

Parity contract (checklist edge case 2): post-I2 scorecard JSON is
BYTE-IDENTICAL to the pre-I2 fixture, modulo

  (a) an EXACT whitelist of the 29 new ScorecardRow key names (the §7.2
      column delta — see test_scorecard_axis_columns.py for the 1:1 table),
      and
  (b) ONE declared normalization: the run-local directory of the synthetic
      DuckDB (it lands verbatim in each row's ``source`` field via
      ``str(db_path)``) is replaced with ``<GOLDEN_TMP>`` on both the
      captured and the compared side.  Everything else — every legacy
      key/value pair, row order, and the ENTIRE ``meta`` subtree
      (run_meta + harness_meta + ranking_statement + ranking) — must be
      byte-identical with no whitelist.

I2 adds no meta keys, so the meta-side whitelist is empty by construction;
that is asserted explicitly, not assumed away (checklist edge case 4).

Coverage note (honest roster accounting): all 20 registered ids appear in
the golden surface — the 2 ids that trade on the synthetic window
(ttc_xauusd, dc-rsi-v5) as rows, the other 18 as deterministic fail-loud
"no_signals" skip entries in ``run_meta`` (the harness card 82d33f73
skip-and-continue path).  Parity therefore covers every registered id's
row-or-skip record plus both ranked/verdict rows.

Tests write only to pytest ``tmp_path_factory`` dirs — never to ``data/``
or any absolute workspace path.

Slice I3 extension (card bea64eb3): the parity surface gains a FULL
ValidationRunner→scorecard wired pass over the same 20 registered ids —
verdicts stamped onto the harness rows via
:func:`tournament.scorecard.row_with_validation_verdict` — proving spec
§6.1 / :368-370 byte-identical ranking under live wiring: row order and
every non-stamped legacy field byte-match the I2 golden surface, meta is
untouched, the "columns" header is the DECLARED I3 schema migration — the
full 45-key tuple in dataclass declaration order (round-2: the
footer repair in test_harness.py was approved and applied; row VALUES
remain byte-equal to the pre-I2 surface, with the legacy 16-key baseline
pinned literally as GOLDEN_LEGACY_COLUMNS), and the whole
wired pass is deterministic under PYTHONHASHSEED=0 vs 12345.  The only
fields the wiring may change are the declared §7.2.1 stamp targets: the
I2 axis whitelist plus the two REUSED stamps (``dsr_pvalue``,
``n_trials_cell``).
"""

from __future__ import annotations

import datetime as dt
import json
import sys
from dataclasses import fields as dc_fields
from pathlib import Path

import duckdb
import pytest

from forex_bot.factory.risk_adjusted_ranking import (
    SelectionSetRanking,
    SelectionSetScore,
)
from forex_bot.factory.templates.registry_template import RegistryBackedTemplate
from forex_bot.factory.validation_runner import CandidateSpec, run_validation_batch
from tournament import STRATEGY_CLASS_MAP, TournamentHarness
from tournament.harness import _build_strategy_instance
from tournament.scorecard import (
    SCORECARD_ROW_COLUMNS,
    Scorecard,
    ranked_scorecard_from_selection_set,
    ranking_ordering_statement,
    render_scorecard_json,
    row_with_validation_verdict,
)

# ── Capture provenance (pinned — do not edit without recapturing) ──────────

#: Merge base the fixtures were captured from: local main tip carrying the
#: I1 merge (70981ddd), i.e. the commit this branch cut from, pre-I2.
GOLDEN_CAPTURE_COMMIT = "70981ddd1cc1003184972b4472b5c014fad04e21"

#: The single declared normalization (see module docstring §b).
GOLDEN_TMP = "<GOLDEN_TMP>"

#: The legacy 16-column header (the pre-I2 schema) — LITERAL, not derived
#: from SCORECARD_ROW_COLUMNS: the I3 header migration (card bea64eb3
#: round-2, footer repair approved) extended the canonical header to the
#: full 45-key tuple, so the byte-parity baseline is pinned independently
#: of it.
GOLDEN_LEGACY_COLUMNS: frozenset[str] = frozenset({
    "strategy_id",
    "symbol",
    "timeframe",
    "return_pct",
    "max_dd_pct",
    "daily_dd_breaches",
    "total_dd_breaches",
    "trade_count",
    "source",
    "cost_modeled",
    "rank",
    "dsr_pvalue",
    "fdr_qvalue",
    "bh_rejected",
    "n_trials_cell",
    "n_trials_selection",
})

#: Exact new-key whitelist — the §7.2 ScorecardRow column delta (29 names).
#: Cross-checked against the live dataclass in
#: test_whitelist_is_exactly_the_i2_column_delta below; any schema drift on
#: either side fails there FIRST, so this list can never silently mask a
#: non-whitelisted change.
GOLDEN_WHITELIST: frozenset[str] = frozenset({
    # SignalAxis (§4.3 → §7.2)
    "signal_final_score_last",
    "signal_final_score_mean_unblocked",
    "signal_strategy_score_last",
    "signal_confluence_boost_last",
    "signal_gates_passed_last",
    "signal_gates_failed_last",
    "signal_blocked_last",
    "signal_block_reason_last",
    "signal_block_rate",
    "n_signals_scored",
    "n_signals_blocked",
    "n_missing_signal",
    "n_missing_meta",
    # MetaAxis (§4.4 → §7.2)
    "meta_probability_mean",
    "meta_probability_p10",
    "meta_brier_score",
    "meta_n_trades_scored",
    "primary_confidence_mean",
    # ValidityAxis (§4.5 + §4.6 → §7.2)
    "pbo_value",
    "pbo_ci_lower",
    "pbo_ci_upper",
    "pbo_tier",
    "pbo_absent_cause",
    "validity_source",
    "dsr_value",
    "dsr_computed",
    "dsr_pvalue_computed",
    "cpcv_n_paths",
    # schema marker
    "validity_schema_version",
})

#: M1 default each whitelisted key must carry on the legacy (unpopulated)
#: path.
_M1_DEFAULTS: dict[str, object] = {
    "pbo_tier": "NOT_APPLICABLE",
    "validity_source": "NOT_APPLICABLE",
    "pbo_absent_cause": "PBO_PRESENT",
    "validity_schema_version": "0",
}


def _m1_default_for(key: str) -> object:
    return _M1_DEFAULTS.get(key, None)


#: harness_meta keys added AFTER the golden capture (commit 097d644d,
#: card 6050b7f4 m1 — holdout-exclusion assert in the bar loader; card
#: 5e494156, 2026-11-27): the loader records enforcement + scanned
#: registry in bar_window_meta. Declared, value-asserted, and stripped
#: before byte-compare — never silently ignored. Values are deterministic
#: on the synthetic capture DB: exclusion is unconditionally "enforced"
#: (harness.py:675) and the synthetic DB has no holdout tables ⇒
#: registry_description() == "none".
GOLDEN_POST_CAPTURE_META_KEYS: dict[str, object] = {
    "holdout_exclusion": "enforced",
    "holdout_registry": "none",
    # Card 74760935 spread-schema adapter (post-capture): provenance of the
    # synthesized spread column; the synthetic capture DB carries a literal
    # spread_pips column.
    "spread_pips_source": "bars.spread_pips_column",
}


def _assert_post_capture_meta_values(meta: dict) -> None:
    """Post-capture harness_meta keys must carry their exact expected values."""
    hm = meta.get("harness_meta", {})
    for key, expected in GOLDEN_POST_CAPTURE_META_KEYS.items():
        assert hm.get(key) == expected, (
            f"post-capture harness_meta key {key!r} = {hm.get(key)!r}, "
            f"expected {expected!r}"
        )


def _strip_post_capture_meta(meta: dict) -> dict:
    """Return meta minus the declared post-capture harness_meta keys."""
    hm = meta.get("harness_meta")
    stripped = dict(meta)
    if isinstance(hm, dict):
        stripped["harness_meta"] = {
            k: v for k, v in hm.items() if k not in GOLDEN_POST_CAPTURE_META_KEYS
        }
    return stripped


def _assert_meta_matches_fixture(actual_meta: dict, fixture_meta: dict, label: str) -> None:
    """Deep-equal with a key-level drift message (never a truncated diff)."""
    a = _strip_post_capture_meta(actual_meta)
    _assert_post_capture_meta_values(actual_meta)
    if a == fixture_meta:
        return
    a_hm = a.get("harness_meta", {})
    f_hm = fixture_meta.get("harness_meta", {})
    hm_extra = {k: a_hm[k] for k in sorted(set(a_hm) - set(f_hm))}
    hm_missing = sorted(set(f_hm) - set(a_hm))
    hm_drifted = {
        k: (f_hm[k], a_hm[k]) for k in sorted(set(f_hm) & set(a_hm)) if f_hm[k] != a_hm[k]
    }
    assert a == fixture_meta, (
        f"{label}: meta drift beyond the declared post-capture keys — "
        f"top-level-extra={sorted(set(a) - set(fixture_meta))} "
        f"top-level-missing={sorted(set(fixture_meta) - set(a))} "
        f"harness_meta-extra={hm_extra} harness_meta-missing={hm_missing} "
        f"harness_meta-drifted={hm_drifted}"
    )


# ── Deterministic builders (byte-identical to the capture run) ─────────────

N_BARS = 360


def _make_synthetic_duckdb(db_path: Path, n_bars: int = N_BARS) -> None:
    """Deterministic synthetic USDJPY H1 bars — identical to the capture script."""
    con = duckdb.connect(str(db_path))
    try:
        con.execute(
            "CREATE TABLE bars (symbol VARCHAR, timeframe VARCHAR, timestamp_utc BIGINT, "
            "open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE, volume BIGINT, spread_pips DOUBLE)"
        )
        anchor = dt.datetime(2024, 6, 3, tzinfo=dt.timezone.utc)
        base = int(anchor.timestamp())
        rows = []
        price = 150.0
        for i in range(n_bars):
            wave = (i % 12) - 6
            price = price + wave * 0.05
            o = price
            c = price + wave * 0.02
            h = max(o, c) + 0.08
            el = min(o, c) - 0.08
            rows.append(("USDJPY", "H1", base + i * 3600, o, h, el, c, 1000, 1.2))
        con.executemany("INSERT INTO bars VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
    finally:
        con.close()


def _fixed_ranking() -> SelectionSetRanking:
    """Fixed 2-cell / 4-candidate selection set — identical to the capture script.

    2 discoveries (dsr_pvalue <= DEFAULT_DSR_ALPHA=0.05 with BH rejects), 1
    non-discovery, 1 BH-degenerate (no verdict).  All candidates miss
    ``rows_by_candidate_id`` so every ranked row exercises the placeholder
    branch deterministically.
    """

    def score(cell, cid, rank, p, q, bh_rej, bh_no, dsr, nobs, sr):
        return SelectionSetScore(
            cell_key=cell,
            candidate_id=cid,
            rank=rank,
            p_value=p,
            q_value=q,
            bh_rejected=bh_rej,
            bh_reject=bh_no,
            dsr_pvalue=dsr,
            n_trials_cell=12,
            n_trials_selection=24,
            n_obs=nobs,
            observed_sr_per_bar=sr,
            observed_sr_annual=sr * 252.0,
        )

    cells = {
        ("srmr", "USDJPY", "H1"): [
            score(("srmr", "USDJPY", "H1"), "srmr_plus", 1, 0.004, 0.008, True, False, 0.012, 360, 0.0102),
            score(("srmr", "USDJPY", "H1"), "bb_rsi_reversion", 2, 0.310, 0.620, False, False, 0.880, 360, -0.0031),
        ],
        ("mom", "USDJPY", "H1"): [
            score(("mom", "USDJPY", "H1"), "momentum_m15", 1, 0.021, 0.042, True, False, 0.033, 360, 0.0077),
            score(("mom", "USDJPY", "H1"), "trial_9", 2, 0.500, 0.833, False, True, 1.0, 360, 0.0004),
        ],
    }
    return SelectionSetRanking(cells=cells, n_trials=24, n_cells=2, alpha=0.10)


# ── The pre-I2 golden fixtures (captured at GOLDEN_CAPTURE_COMMIT) ─────────

GOLDEN_UNRANKED_JSON = r'''{
  "columns": [
    "strategy_id",
    "symbol",
    "timeframe",
    "return_pct",
    "max_dd_pct",
    "daily_dd_breaches",
    "total_dd_breaches",
    "trade_count",
    "source",
    "cost_modeled",
    "rank",
    "dsr_pvalue",
    "fdr_qvalue",
    "bh_rejected",
    "n_trials_cell",
    "n_trials_selection",
    "signal_final_score_last",
    "signal_final_score_mean_unblocked",
    "signal_strategy_score_last",
    "signal_confluence_boost_last",
    "signal_gates_passed_last",
    "signal_gates_failed_last",
    "signal_blocked_last",
    "signal_block_reason_last",
    "signal_block_rate",
    "n_signals_scored",
    "n_signals_blocked",
    "n_missing_signal",
    "n_missing_meta",
    "meta_probability_mean",
    "meta_probability_p10",
    "meta_brier_score",
    "meta_n_trades_scored",
    "primary_confidence_mean",
    "pbo_value",
    "pbo_ci_lower",
    "pbo_ci_upper",
    "pbo_tier",
    "pbo_absent_cause",
    "validity_source",
    "dsr_value",
    "dsr_computed",
    "dsr_pvalue_computed",
    "cpcv_n_paths",
    "validity_schema_version"
  ],
  "meta": {
    "harness_meta": {
      "bars_loaded": 360,
      "end_date": null,
      "first_bar_utc": "2024-06-03T00:00:00+00:00",
      "last_bar_utc": "2024-06-17T23:00:00+00:00",
      "raw_duckdb_rows": 360,
      "start_date": null,
      "symbol": "USDJPY",
      "timeframe": "H1"
    },
    "ranking_statement": "harness produced no ranking \u2014 rows are UNORDERED and must not be presented as a leaderboard (no DSR/BH-FDR selection-set pass was run)",
    "run_meta": {
      "bb_rsi_reversion": {
        "bars_processed": 360,
        "error": "strategy 'bb_rsi_reversion' produced 0 signals on USDJPY/H1 window None..None (bars_processed=360, signals=0)",
        "reason": "no_signals",
        "signals": 0,
        "skipped": true,
        "trades": 0
      },
      "dc-rsi-v5": {
        "signals": 26,
        "skipped": false,
        "trades": 26
      },
      "donchian_atr_trend_v1": {
        "bars_processed": 360,
        "error": "strategy 'donchian_atr_trend_v1' produced 0 signals on USDJPY/H1 window None..None (bars_processed=360, signals=0)",
        "reason": "no_signals",
        "signals": 0,
        "skipped": true,
        "trades": 0
      },
      "donchian_atr_trend_v2": {
        "bars_processed": 360,
        "error": "strategy 'donchian_atr_trend_v2' produced 0 signals on USDJPY/H1 window None..None (bars_processed=360, signals=0)",
        "reason": "no_signals",
        "signals": 0,
        "skipped": true,
        "trades": 0
      },
      "dual_tf_squeeze_pro": {
        "bars_processed": 360,
        "error": "strategy 'dual_tf_squeeze_pro' produced 0 signals on USDJPY/H1 window None..None (bars_processed=360, signals=0)",
        "reason": "no_signals",
        "signals": 0,
        "skipped": true,
        "trades": 0
      },
      "killzone_momentum": {
        "bars_processed": 360,
        "error": "strategy 'killzone_momentum' produced 0 signals on USDJPY/H1 window None..None (bars_processed=360, signals=0)",
        "reason": "no_signals",
        "signals": 0,
        "skipped": true,
        "trades": 0
      },
      "kz-adx-v5": {
        "bars_processed": 360,
        "error": "strategy 'kz-adx-v5' produced 0 signals on USDJPY/H1 window None..None (bars_processed=360, signals=0)",
        "reason": "no_signals",
        "signals": 0,
        "skipped": true,
        "trades": 0
      },
      "london_breakout_retest": {
        "bars_processed": 360,
        "error": "strategy 'london_breakout_retest' produced 0 signals on USDJPY/H1 window None..None (bars_processed=360, signals=0)",
        "reason": "no_signals",
        "signals": 0,
        "skipped": true,
        "trades": 0
      },
      "momentum_atr_breakout": {
        "bars_processed": 360,
        "error": "strategy 'momentum_atr_breakout' produced 0 signals on USDJPY/H1 window None..None (bars_processed=360, signals=0)",
        "reason": "no_signals",
        "signals": 0,
        "skipped": true,
        "trades": 0
      },
      "momentum_donchian": {
        "bars_processed": 360,
        "error": "strategy 'momentum_donchian' produced 0 signals on USDJPY/H1 window None..None (bars_processed=360, signals=0)",
        "reason": "no_signals",
        "signals": 0,
        "skipped": true,
        "trades": 0
      },
      "momentum_m15": {
        "bars_processed": 360,
        "error": "strategy 'momentum_m15' produced 0 signals on USDJPY/H1 window None..None (bars_processed=360, signals=0)",
        "reason": "no_signals",
        "signals": 0,
        "skipped": true,
        "trades": 0
      },
      "momentum_ma_trend": {
        "bars_processed": 360,
        "error": "strategy 'momentum_ma_trend' produced 0 signals on USDJPY/H1 window None..None (bars_processed=360, signals=0)",
        "reason": "no_signals",
        "signals": 0,
        "skipped": true,
        "trades": 0
      },
      "rsi_threshold": {
        "bars_processed": 360,
        "error": "strategy 'rsi_threshold' produced 0 signals on USDJPY/H1 window None..None (bars_processed=360, signals=0)",
        "reason": "no_signals",
        "signals": 0,
        "skipped": true,
        "trades": 0
      },
      "session_range_mean_reversion": {
        "bars_processed": 360,
        "error": "strategy 'session_range_mean_reversion' produced 0 signals on USDJPY/H1 window None..None (bars_processed=360, signals=0)",
        "reason": "no_signals",
        "signals": 0,
        "skipped": true,
        "trades": 0
      },
      "session_range_mr_ict_filtered": {
        "bars_processed": 360,
        "error": "strategy 'session_range_mr_ict_filtered' produced 0 signals on USDJPY/H1 window None..None (bars_processed=360, signals=0)",
        "reason": "no_signals",
        "signals": 0,
        "skipped": true,
        "trades": 0
      },
      "sq-vol-v5": {
        "bars_processed": 360,
        "error": "strategy 'sq-vol-v5' produced 0 signals on USDJPY/H1 window None..None (bars_processed=360, signals=0)",
        "reason": "no_signals",
        "signals": 0,
        "skipped": true,
        "trades": 0
      },
      "srmr_plus": {
        "bars_processed": 360,
        "error": "strategy 'srmr_plus' produced 0 signals on USDJPY/H1 window None..None (bars_processed=360, signals=0)",
        "reason": "no_signals",
        "signals": 0,
        "skipped": true,
        "trades": 0
      },
      "ttc_xauusd": {
        "signals": 257,
        "skipped": false,
        "trades": 257
      },
      "volatility_regime_breakout": {
        "bars_processed": 360,
        "error": "strategy 'volatility_regime_breakout' produced 0 signals on USDJPY/H1 window None..None (bars_processed=360, signals=0)",
        "reason": "no_signals",
        "signals": 0,
        "skipped": true,
        "trades": 0
      },
      "volatility_squeeze": {
        "bars_processed": 360,
        "error": "strategy 'volatility_squeeze' produced 0 signals on USDJPY/H1 window None..None (bars_processed=360, signals=0)",
        "reason": "no_signals",
        "signals": 0,
        "skipped": true,
        "trades": 0
      }
    }
  },
  "rows": [
    {
      "bh_rejected": null,
      "cost_modeled": false,
      "daily_dd_breaches": 1,
      "dsr_pvalue": null,
      "fdr_qvalue": null,
      "max_dd_pct": 27.458,
      "n_trials_cell": null,
      "n_trials_selection": null,
      "rank": 0,
      "return_pct": -27.7076,
      "source": "<GOLDEN_TMP>/golden.duckdb",
      "strategy_id": "ttc_xauusd",
      "symbol": "USDJPY",
      "timeframe": "H1",
      "total_dd_breaches": 8,
      "trade_count": 257
    },
    {
      "bh_rejected": null,
      "cost_modeled": false,
      "daily_dd_breaches": 0,
      "dsr_pvalue": null,
      "fdr_qvalue": null,
      "max_dd_pct": 11.3615,
      "n_trials_cell": null,
      "n_trials_selection": null,
      "rank": 0,
      "return_pct": -12.2191,
      "source": "<GOLDEN_TMP>/golden.duckdb",
      "strategy_id": "dc-rsi-v5",
      "symbol": "USDJPY",
      "timeframe": "H1",
      "total_dd_breaches": 2,
      "trade_count": 26
    }
  ]
}'''

GOLDEN_RANKED_JSON = r'''{
  "columns": [
    "strategy_id",
    "symbol",
    "timeframe",
    "return_pct",
    "max_dd_pct",
    "daily_dd_breaches",
    "total_dd_breaches",
    "trade_count",
    "source",
    "cost_modeled",
    "rank",
    "dsr_pvalue",
    "fdr_qvalue",
    "bh_rejected",
    "n_trials_cell",
    "n_trials_selection",
    "signal_final_score_last",
    "signal_final_score_mean_unblocked",
    "signal_strategy_score_last",
    "signal_confluence_boost_last",
    "signal_gates_passed_last",
    "signal_gates_failed_last",
    "signal_blocked_last",
    "signal_block_reason_last",
    "signal_block_rate",
    "n_signals_scored",
    "n_signals_blocked",
    "n_missing_signal",
    "n_missing_meta",
    "meta_probability_mean",
    "meta_probability_p10",
    "meta_brier_score",
    "meta_n_trades_scored",
    "primary_confidence_mean",
    "pbo_value",
    "pbo_ci_lower",
    "pbo_ci_upper",
    "pbo_tier",
    "pbo_absent_cause",
    "validity_source",
    "dsr_value",
    "dsr_computed",
    "dsr_pvalue_computed",
    "cpcv_n_paths",
    "validity_schema_version"
  ],
  "meta": {
    "harness_meta": {
      "symbol": "USDJPY",
      "timeframe": "H1"
    },
    "ranking": {
      "alpha": 0.1,
      "method": "dsr_bh_fdr_selection_set",
      "n_candidates": 4,
      "n_cells": 2,
      "n_discoveries": 2,
      "n_trials": 24,
      "order_key": "is_discovery desc, dsr_pvalue asc, fdr_qvalue asc, candidate_id asc"
    },
    "ranking_statement": "ranked by DSR + BH-FDR over N=24 trials (2 discoveries) \u2014 is_discovery desc, dsr_pvalue asc, fdr_qvalue asc, candidate_id asc"
  },
  "rows": [
    {
      "bh_rejected": true,
      "cost_modeled": false,
      "daily_dd_breaches": 0,
      "dsr_pvalue": 0.012,
      "fdr_qvalue": 0.008,
      "max_dd_pct": 0.0,
      "n_trials_cell": 12,
      "n_trials_selection": 24,
      "rank": 1,
      "return_pct": 0.0,
      "source": "selection_set_statistical_only",
      "strategy_id": "srmr_plus",
      "symbol": "USDJPY",
      "timeframe": "H1",
      "total_dd_breaches": 0,
      "trade_count": 0
    },
    {
      "bh_rejected": true,
      "cost_modeled": false,
      "daily_dd_breaches": 0,
      "dsr_pvalue": 0.033,
      "fdr_qvalue": 0.042,
      "max_dd_pct": 0.0,
      "n_trials_cell": 12,
      "n_trials_selection": 24,
      "rank": 2,
      "return_pct": 0.0,
      "source": "selection_set_statistical_only",
      "strategy_id": "momentum_m15",
      "symbol": "USDJPY",
      "timeframe": "H1",
      "total_dd_breaches": 0,
      "trade_count": 0
    },
    {
      "bh_rejected": false,
      "cost_modeled": false,
      "daily_dd_breaches": 0,
      "dsr_pvalue": 0.88,
      "fdr_qvalue": 0.62,
      "max_dd_pct": 0.0,
      "n_trials_cell": 12,
      "n_trials_selection": 24,
      "rank": 3,
      "return_pct": 0.0,
      "source": "selection_set_statistical_only",
      "strategy_id": "bb_rsi_reversion",
      "symbol": "USDJPY",
      "timeframe": "H1",
      "total_dd_breaches": 0,
      "trade_count": 0
    },
    {
      "bh_rejected": false,
      "cost_modeled": false,
      "daily_dd_breaches": 0,
      "dsr_pvalue": 1.0,
      "fdr_qvalue": 0.833,
      "max_dd_pct": 0.0,
      "n_trials_cell": 12,
      "n_trials_selection": 24,
      "rank": 4,
      "return_pct": 0.0,
      "source": "selection_set_statistical_only",
      "strategy_id": "trial_9",
      "symbol": "USDJPY",
      "timeframe": "H1",
      "total_dd_breaches": 0,
      "trade_count": 0
    }
  ]
}'''


# ── Fixtures ────────────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def golden_db(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """One deterministic synthetic DuckDB shared by the module's tests."""
    run_dir = tmp_path_factory.mktemp("golden_i2")
    db = run_dir / "golden.duckdb"
    _make_synthetic_duckdb(db)
    return db


@pytest.fixture(scope="module")
def golden_run(golden_db: Path) -> dict:
    """One full harness run over all 20 registered ids, rendered + normalized."""
    ids = list(STRATEGY_CLASS_MAP)
    sc = TournamentHarness(strategy_ids=ids, db_path=golden_db).run()
    raw = render_scorecard_json(sc, include_meta=True)
    # The single declared normalization: the run-local db dir appears only
    # in each row's ``source`` field (mirrors the capture script exactly).
    normalized = raw.replace(str(golden_db.parent), GOLDEN_TMP)
    return {
        "raw": normalized,
        "parsed": json.loads(normalized),
        "ids": ids,
        "raw_unnormalized": raw,
    }


# ── Whitelist integrity ────────────────────────────────────────────────────


def test_whitelist_is_exactly_the_i2_column_delta() -> None:
    """GOLDEN_WHITELIST == (live ScorecardRow fields − legacy 16 columns).

    Derived from the LIVE dataclass against the LITERAL legacy-16 set —
    not from SCORECARD_ROW_COLUMNS, which the I3 header migration (card
    bea64eb3 round-2) extended to the full 45-key tuple.  If the schema
    or the whitelist drifts in either direction, this fails before any
    parity assertion can silently mask a change.
    """
    legacy = GOLDEN_LEGACY_COLUMNS
    live_new = {f.name for f in dc_fields(_row_cls())} - set(legacy)
    assert live_new == set(GOLDEN_WHITELIST), (
        f"whitelist drift: schema_only={sorted(live_new - set(GOLDEN_WHITELIST))} "
        f"whitelist_only={sorted(set(GOLDEN_WHITELIST) - live_new)}"
    )
    assert len(GOLDEN_WHITELIST) == 29
    # The whitelist never covers legacy or meta vocabulary.
    assert not (set(GOLDEN_WHITELIST) & legacy)
    # I3 header migration cross-check (round-2): the canonical header is
    # exactly the declared schema — legacy 16 + whitelisted delta, 45 keys
    # total, in dataclass declaration order.  Byte-parity scope is UNCHANGED:
    # the header is the declared migration; every row VALUE below stays
    # byte-compared against the pre-I2 surface.
    assert list(SCORECARD_ROW_COLUMNS) == [f.name for f in dc_fields(_row_cls())]
    assert set(SCORECARD_ROW_COLUMNS) == set(legacy) | set(GOLDEN_WHITELIST)
    assert len(SCORECARD_ROW_COLUMNS) == 45


def _row_cls() -> type:
    from tournament.scorecard import ScorecardRow

    return ScorecardRow


# ── Roster coverage ────────────────────────────────────────────────────────


def test_golden_roster_is_all_twenty_registered_ids(golden_run: dict) -> None:
    """The parity surface covers every registered id (17 map + 3 confluence)."""
    ids = golden_run["ids"]
    assert len(ids) == 20
    assert ids == list(STRATEGY_CLASS_MAP)
    fixture = json.loads(GOLDEN_UNRANKED_JSON)
    fixture_ids = set(fixture["meta"]["run_meta"])
    actual_ids = set(golden_run["parsed"]["meta"]["run_meta"])
    assert fixture_ids == set(ids), "fixture roster drifted from STRATEGY_CLASS_MAP"
    assert actual_ids == set(ids)
    # Rows exist for exactly the ids run_meta marks skipped=False.
    traded = {k for k, v in golden_run["parsed"]["meta"]["run_meta"].items() if not v.get("skipped")}
    row_ids = {r["strategy_id"] for r in golden_run["parsed"]["rows"]}
    assert row_ids == traded == {"ttc_xauusd", "dc-rsi-v5"}


# ── Run-level determinism (sanity for the fixture mechanism) ───────────────


def test_harness_runs_are_byte_identical(golden_db: Path) -> None:
    """Two harness runs on the same db produce byte-identical JSON.

    Mirrors the existing smoke-parity pattern (tests/test_tournament_smoke_
    parity.py) on the trading subset — cheap insurance that a parity failure
    below means "I2 changed something", never "the run is flaky".
    """
    ids = ["ttc_xauusd", "dc-rsi-v5"]
    sc1 = TournamentHarness(strategy_ids=ids, db_path=golden_db).run()
    sc2 = TournamentHarness(strategy_ids=ids, db_path=golden_db).run()
    assert render_scorecard_json(sc1, include_meta=True) == render_scorecard_json(
        sc2, include_meta=True
    )


# ── The golden parity itself ───────────────────────────────────────────────


def test_golden_parity_unranked_byte_identical_modulo_whitelist(golden_run: dict) -> None:
    """Post-I2 output, new keys stripped, re-renders to the fixture BYTES.

    Strongest honest form of "byte-identical modulo the whitelist": parse
    the post-I2 render, verify (1) the new-key delta per row is EXACTLY the
    whitelist (all 29 present, nothing else, no legacy key lost), (2) every
    whitelisted key carries its M1 default on the legacy path, (3) every
    legacy value is deep-equal, then (4) strip the whitelisted keys and
    re-render with the renderer's exact dumps parameters — the result must
    equal the captured pre-I2 fixture byte-for-byte.
    """
    fixture = json.loads(GOLDEN_UNRANKED_JSON)
    actual = golden_run["parsed"]

    assert len(actual["rows"]) == len(fixture["rows"])
    for i, (fx_row, ac_row) in enumerate(zip(fixture["rows"], actual["rows"])):
        fx_keys, ac_keys = set(fx_row), set(ac_row)
        gone = fx_keys - ac_keys
        added = ac_keys - fx_keys
        assert not gone, f"row {i}: legacy keys disappeared: {sorted(gone)}"
        assert added == set(GOLDEN_WHITELIST), (
            f"row {i}: new-key delta is not exactly the whitelist — "
            f"missing={sorted(set(GOLDEN_WHITELIST) - added)} "
            f"unexpected={sorted(added - set(GOLDEN_WHITELIST))}"
        )
        for key in GOLDEN_WHITELIST:
            assert ac_row[key] == _m1_default_for(key), (
                f"row {i}: new key {key!r} must carry its M1 default on the "
                f"legacy path, got {ac_row[key]!r}"
            )
        drifted = {k: (fx_row[k], ac_row[k]) for k in fx_keys if fx_row[k] != ac_row[k]}
        assert not drifted, f"row {i}: legacy values drifted: {drifted}"

    # Byte-level: strip whitelisted keys, re-render exactly like
    # render_scorecard_json does, compare to the captured bytes.
    stripped = {
        "columns": actual["columns"],
        "rows": [
            {k: v for k, v in row.items() if k not in GOLDEN_WHITELIST}
            for row in actual["rows"]
        ],
        # Post-capture holdout keys (097d644d) declared + stripped, not ignored.
        "meta": _strip_post_capture_meta(actual["meta"]),
    }
    _assert_post_capture_meta_values(actual["meta"])
    re_rendered = json.dumps(stripped, indent=2, sort_keys=True, default=str)
    assert re_rendered == GOLDEN_UNRANKED_JSON, (
        "post-I2 output is not byte-parity with the pre-I2 fixture "
        f"(capture commit {GOLDEN_CAPTURE_COMMIT}); diff the re-rendered "
        "payload against GOLDEN_UNRANKED_JSON"
    )


def test_golden_parity_meta_is_fully_untouched(golden_run: dict) -> None:
    """meta (run_meta + harness_meta + ranking_statement) has NO whitelist.

    I2 adds no meta keys, so the meta subtree must deep-equal the fixture
    exactly.  A strict consumer iterating or hashing meta keys keeps
    working unchanged (checklist edge case 4 / AC3).
    """
    fixture = json.loads(GOLDEN_UNRANKED_JSON)
    actual = golden_run["parsed"]
    # Post-capture holdout keys (097d644d, card 6050b7f4 m1) are the single
    # declared meta delta since the capture; everything else must deep-equal.
    _assert_post_capture_meta_values(actual["meta"])
    _assert_meta_matches_fixture(actual["meta"], fixture["meta"], "unranked")
    assert set(actual["meta"].keys()) == set(fixture["meta"].keys())
    assert set(actual["meta"]["run_meta"].keys()) == set(fixture["meta"]["run_meta"].keys())
    assert actual["columns"] == fixture["columns"]


def test_golden_parity_ranked_meta_ranking_untouched() -> None:
    """Ranked/verdict path: rows modulo whitelist, meta byte-identical.

    Covers meta['ranking'] additions (there are none — asserted) and proves
    the verdict-stamped rows (rank/dsr/fdr/trials stamped by
    ranked_scorecard_from_selection_set's replace() path) also stay
    byte-identical modulo the I2 column delta.
    """
    fixture = json.loads(GOLDEN_RANKED_JSON)
    sc = ranked_scorecard_from_selection_set(
        _fixed_ranking(),
        rows_by_candidate_id={},
        meta={"harness_meta": {"symbol": "USDJPY", "timeframe": "H1"}},
    )
    raw = render_scorecard_json(sc, include_meta=True)
    actual = json.loads(raw)

    # meta — including meta['ranking'] — must be untouched (no whitelist).
    assert actual["meta"] == fixture["meta"]
    assert set(actual["meta"]["ranking"]) == {
        "method",
        "n_trials",
        "n_cells",
        "n_candidates",
        "n_discoveries",
        "alpha",
        "order_key",
    }
    # The attestation consumer reads the ranked scorecard unchanged.
    assert ranking_ordering_statement(sc) == fixture["meta"]["ranking_statement"]

    # rows — same exact-whitelist machinery as the unranked scenario.
    assert len(actual["rows"]) == len(fixture["rows"])
    for i, (fx_row, ac_row) in enumerate(zip(fixture["rows"], actual["rows"])):
        fx_keys, ac_keys = set(fx_row), set(ac_row)
        assert not (fx_keys - ac_keys), f"row {i}: legacy keys disappeared"
        assert ac_keys - fx_keys == set(GOLDEN_WHITELIST), (
            f"row {i}: new-key delta is not exactly the whitelist"
        )
        for key in GOLDEN_WHITELIST:
            assert ac_row[key] == _m1_default_for(key), f"row {i}: {key} default drifted"
        assert {k: fx_row[k] for k in fx_keys} == {k: ac_row[k] for k in fx_keys}, (
            f"row {i}: legacy verdict values drifted"
        )

    stripped = {
        "columns": actual["columns"],
        "rows": [
            {k: v for k, v in row.items() if k not in GOLDEN_WHITELIST}
            for row in actual["rows"]
        ],
        "meta": actual["meta"],
    }
    assert json.dumps(stripped, indent=2, sort_keys=True, default=str) == GOLDEN_RANKED_JSON


# ═══ Slice I3 (card bea64eb3): full ValidationRunner→scorecard wired pass ═══
# Spec §6.1 / :368-370 and checklist edge case 2: with the axes wiring LIVE,
# the default path's ranking must stay byte-identical — additive columns
# only.  The wired pass below runs the SAME harness over the SAME 20
# registered ids on the SAME synthetic DuckDB, validates every id through a
# real :class:`ValidationRunner` (registry pass-through templates, the
# front-door bridge), stamps the verdicts onto the harness rows, renders
# with the exact I2 machinery, and byte-compares rank order + legacy
# fields against the pre-I2 fixture.

#: Keys the wiring is ALLOWED to change vs the golden surface: the §7.2.1
#: stamp targets = the I2 axis whitelist + the two REUSED verdict columns.
I3_STAMP_TARGETS: frozenset[str] = GOLDEN_WHITELIST | {"dsr_pvalue", "n_trials_cell"}


def _fresh_golden_db(tmp: Path) -> Path:
    """Build a fresh deterministic golden DuckDB at ``tmp/golden.duckdb``."""
    db = tmp / "golden.duckdb"
    _make_synthetic_duckdb(db)
    return db


def _bars_from_golden_db(db: Path) -> list:
    """The exact bars the harness trades on, as runner-consumable Bar rows."""
    from backtest.engine import Bar

    con = duckdb.connect(str(db))
    try:
        raw = con.execute(
            "SELECT timestamp_utc, open, high, low, close, volume, spread_pips "
            "FROM bars WHERE symbol = 'USDJPY' AND timeframe = 'H1' "
            "ORDER BY timestamp_utc"
        ).fetchall()
    finally:
        con.close()
    return [
        Bar(
            time=dt.datetime.fromtimestamp(r[0], tz=dt.timezone.utc),
            open=float(r[1]),
            high=float(r[2]),
            low=float(r[3]),
            close=float(r[4]),
            volume=float(r[5]),
            spread_pips=float(r[6]),
        )
        for r in raw
    ]


def _candidates_for_registered_ids(ids: list[str], bars: list) -> list[CandidateSpec]:
    """One registry pass-through candidate per registered id (front-door shape)."""
    out: list[CandidateSpec] = []
    for sid in ids:
        strategy = _build_strategy_instance(sid, "USDJPY")
        # Bind per-iteration (B023): each template's builder captures its own
        # strategy instance, exactly like tournament.front_door.build_candidates.
        bound = strategy
        template = RegistryBackedTemplate(
            archetype_id=f"registry_{sid}",
            description=f"registry pass-through for the I3 parity pass ({sid})",
            default_pairs=("USDJPY",),
            default_timeframes=("H1",),
            regime_affinity=("TRENDING", "CHOPPY", "VOLATILE", "QUIET"),
            builder=lambda params, pair, _s=bound: _s,  # type: ignore[misc]
        )
        out.append(
            CandidateSpec(
                candidate_id=sid,
                template=template,
                params={},  # identity build ⇒ PBO not attempted (§4.6d cause i)
                pair="USDJPY",
                timeframe="H1",
                bars=bars,
                oos_unlocked=False,
            )
        )
    return out


def _wired_full_pass_normalized(db: Path) -> str:
    """Harness run + ValidationRunner verdicts + row stamps, I2-normalized.

    Reuses the I2 capture/normalization machinery verbatim: same builders,
    same renderer, and the single declared normalization (exact-literal
    tmp replace of the run-local db directory).
    """
    ids = list(STRATEGY_CLASS_MAP)
    sc = TournamentHarness(strategy_ids=ids, db_path=db).run()
    bars = _bars_from_golden_db(db)
    verdicts = run_validation_batch(_candidates_for_registered_ids(ids, bars))
    by_id = {v.candidate_id: v for v in verdicts}
    assert set(by_id) == set(ids), "every registered id must produce a verdict"
    rows = [
        row_with_validation_verdict(r, by_id[r.strategy_id])
        if r.strategy_id in by_id
        else r
        for r in sc.rows
    ]
    wired = Scorecard(rows=rows, meta=sc.meta)
    raw = render_scorecard_json(wired, include_meta=True)
    return raw.replace(str(db.parent), GOLDEN_TMP)


_WIRED_PASS_SUBPROCESS = r'''
import importlib.util
import os
import sys
from pathlib import Path
import tempfile

root = Path(sys.argv[1])
seed = sys.argv[2]
test_file = Path(sys.argv[3])
sys.path.insert(0, str(root / "src" / "forex_bot"))
sys.path.insert(0, str(root / "src"))

spec = importlib.util.spec_from_file_location("parity_module", test_file)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)

with tempfile.TemporaryDirectory(prefix="golden_i3_seed_") as tmp:
    db = module._fresh_golden_db(Path(tmp))
    normalized = module._wired_full_pass_normalized(db)
sys.stdout.write(normalized)
'''


@pytest.fixture(scope="module")
def wired_run(golden_db: Path) -> dict:
    """The full wired pass (harness + runner + stamps), rendered + normalized."""
    normalized = _wired_full_pass_normalized(golden_db)
    return {"raw": normalized, "parsed": json.loads(normalized)}


def test_wired_full_pass_ranking_and_legacy_fields_byte_identical(
    wired_run: dict,
) -> None:
    """§6.1 / :368-370 — the single most important wired-pass guarantee.

    Against the pre-I2 golden fixture, with the wiring LIVE on all 20 ids:
    (a) row ORDER identical (rank order unchanged); (b) row key delta is
    exactly the I2 whitelist (wiring adds NO new keys); (c) meta — incl.
    the ranking refusal statement — byte-equal; (d) the "columns" header
    equals the declared I3 migration tuple (round-2: the footer repair
    landed and the header moved to the full 45-key schema — the header is
    the schema migration, row VALUES are not); (e) after stripping ONLY the declared
    §7.2.1 stamp targets, every remaining legacy value — rank numbers
    included — byte-matches the fixture.
    """
    fixture = json.loads(GOLDEN_UNRANKED_JSON)
    wired = wired_run["parsed"]

    fx_order = [(r["strategy_id"], r["symbol"], r["timeframe"]) for r in fixture["rows"]]
    w_order = [(r["strategy_id"], r["symbol"], r["timeframe"]) for r in wired["rows"]]
    assert w_order == fx_order, "rank order changed under wiring (§6.1 violation)"

    for i, (fx_row, w_row) in enumerate(zip(fixture["rows"], wired["rows"])):
        assert set(w_row) - set(fx_row) == set(GOLDEN_WHITELIST), (
            f"row {i}: wiring introduced keys beyond the I2 whitelist"
        )
        assert not (set(fx_row) - set(w_row)), f"row {i}: legacy keys disappeared"

    _assert_meta_matches_fixture(wired["meta"], fixture["meta"], "wired")
    assert wired["columns"] == fixture["columns"], (
        "header drifted from the declared 45-key I3 migration"
    )

    wired_stripped = {
        "columns": wired["columns"],
        "rows": [
            {k: v for k, v in row.items() if k not in I3_STAMP_TARGETS}
            for row in wired["rows"]
        ],
        "meta": _strip_post_capture_meta(wired["meta"]),
    }
    fixture_stripped = {
        "columns": fixture["columns"],
        "rows": [
            {k: v for k, v in row.items() if k not in I3_STAMP_TARGETS}
            for row in fixture["rows"]
        ],
        "meta": fixture["meta"],
    }
    assert json.dumps(wired_stripped, indent=2, sort_keys=True, default=str) == json.dumps(
        fixture_stripped, indent=2, sort_keys=True, default=str
    ), "non-stamped legacy fields drifted under wiring (rank/order/values)"


def test_wired_rows_carry_producer_axis_data(wired_run: dict) -> None:
    """The stamps are REAL producer data with §5.1 sentinels — not defaults.

    Every wired row: schema marker bumped (M2), PBO routed (params {} ⇒
    §4.6d cause (i), never zero-filled), the REUSED stamps populated from
    the verdict with the M4 guard, and unwired axes (signal/meta) left as
    None sentinels.
    """
    fixture = json.loads(GOLDEN_UNRANKED_JSON)
    fx_rows = {r["strategy_id"]: r for r in fixture["rows"]}
    for row in wired_run["parsed"]["rows"]:
        sid = row["strategy_id"]
        assert sid in fx_rows
        assert row["validity_schema_version"] == "1.0"
        assert row["pbo_value"] is None  # absent — never 0.0
        assert row["pbo_tier"] == "NOT_APPLICABLE"
        assert row["pbo_absent_cause"] == "NOT_OPTUNA_DERIVED"
        assert row["validity_source"] == "NOT_APPLICABLE"
        assert row["dsr_pvalue"] is not None  # verdict value stamped (was null)
        assert row["dsr_pvalue_computed"] == (row["dsr_pvalue"] != 1.0)  # M4
        assert row["n_trials_cell"] is not None  # verdict n_trials_used stamped
        # §4.3/§4.4 producers are not I3-wired → sentinel absence, no zero-fill.
        assert row["signal_final_score_last"] is None
        assert row["meta_probability_mean"] is None
        assert row["n_signals_scored"] is None


def test_wired_full_pass_dual_seed_deterministic(golden_db: Path, tmp_path: Path) -> None:
    """The full wired pass is byte-identical under PYTHONHASHSEED 0 vs 12345.

    Mirrors the I2 capture discipline (two separate interpreter runs) as a
    standing in-repo test: each seed runs in its own subprocess against its
    own fresh synthetic db, normalizes the run-local path, and all three
    surfaces (both seeds + the in-process run) must be byte-equal.
    """
    import os
    import subprocess

    test_file = Path(__file__).resolve()
    outputs = []
    for seed in ("0", "12345"):
        proc = subprocess.run(
            [sys.executable, "-c", _WIRED_PASS_SUBPROCESS, str(_repo_root()), seed, str(test_file)],
            capture_output=True,
            text=True,
            env={**os.environ, "PYTHONHASHSEED": seed},
            cwd=str(_repo_root()),
            timeout=600,
        )
        assert proc.returncode == 0, (
            f"wired pass failed under PYTHONHASHSEED={seed}: "
            f"{proc.stderr[-2000:]}"
        )
        outputs.append(proc.stdout)
    in_process = _wired_full_pass_normalized(_fresh_golden_db(tmp_path))
    assert outputs[0] == outputs[1] == in_process, (
        "wired pass is not deterministic across hash seeds"
    )
    # The single declared normalization actually applied (no tmp-path leak).
    assert GOLDEN_TMP in outputs[0]


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]
