"""Scorecard — FTMO-aware metric computation + JSON/console rendering.

Card db04d5b5 (walking skeleton).  The scorecard module takes per-strategy
trade lists (output from ``tournament.harness._simulate_trades``) and emits
ranked rows with the canonical column schema:

    strategy_id, symbol, timeframe, return_pct, max_dd_pct,
    daily_dd_breaches (3%), total_dd_breaches (10%), trade_count, source

Two FTMO columns are deliberately SEPARATE — daily breaches (3% per-day
limit) and total breaches (10% total-DD limit) are not aliased and are
not collapsed.  Ranking is deterministic (return_pct DESC, trade_count
DESC, strategy_id ASC) so re-runs produce identical ordering.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field, fields as dc_fields, replace
from datetime import date
from typing import TYPE_CHECKING, Iterable

# Confidence-unification slice I2 (spec v1.1 §7.2): ScorecardRow carries the
# I1 axis vocabulary types (M2 — distinct Literal aliases, not ``str``).
# Spec §4.1 import convention: bare ``scoring``/``forex_bot``-internal
# packages with ``src/forex_bot`` on ``sys.path`` — the same context every
# production entrypoint already sets up (scripts/run_tournament.py,
# scripts/offload/worker_runner.py) along with the pytest root conftest.
# ``unified_score`` imports nothing from ``tournament/``, so there is no
# import cycle, and the module is stdlib-only (no harness cold-start cost).
from scoring.unified_score import (
    NOT_APPLICABLE,
    TierLabel,
    ValiditySource,
    verdict_validity_columns,
)

if TYPE_CHECKING:  # pragma: no cover — import kept cheap at runtime
    from forex_bot.factory.risk_adjusted_ranking import (
        SelectionSetRanking,
        SelectionSetScore,
    )
    from forex_bot.factory.validation_runner import ValidationVerdict


# FTMO defaults are the canonical source of truth for the thresholds.  We
# import lazily so this module remains importable without pulling in
# risk.ftmo_params (which transitively pulls config.sessions etc. and
# inflates the harness cold-start time).
def _ftmo_daily_dd_pct() -> float:
    from risk.ftmo_params import FTMO_DAILY_DD_LIMIT_PCT

    return FTMO_DAILY_DD_LIMIT_PCT * 100.0  # 0.03 -> 3.0


def _ftmo_total_dd_pct() -> float:
    from risk.ftmo_params import FTMO_TOTAL_DD_LIMIT_PCT

    return FTMO_TOTAL_DD_LIMIT_PCT * 100.0  # 0.10 -> 10.0


SCORECARD_ROW_COLUMNS: tuple[str, ...] = (
    "strategy_id",
    "symbol",
    "timeframe",
    "return_pct",
    "max_dd_pct",
    "daily_dd_breaches",
    "total_dd_breaches",
    "trade_count",
    "source",
    # Card c0f284b8: carried in the canonical columns (not only in to_dict())
    # so the rendered JSON "columns" header stays truthful about what each row
    # actually contains.
    "cost_modeled",
    # Card 82b40a95: the statistical verdict columns.  They are ``None``
    # on an unranked single-window row — which is the honest value, not a
    # placeholder: it says "no DSR/BH-FDR pass was computed for this row".
    # The memo tooling reads these to refuse to present an ordering it
    # cannot justify (see :func:`ranking_ordering_statement`).
    "rank",
    "dsr_pvalue",
    "fdr_qvalue",
    "bh_rejected",
    "n_trials_cell",
    "n_trials_selection",
    # ── Card bea64eb3 round-2 (slice I3 header migration) ──
    # NOTE: I2 deliberately left this header at the legacy 16-tuple — that
    # slice was additive-only and byte parity included the rendered
    # "columns" header — with the canonical header migration gated on the
    # test_harness.py footer repair.  That repair is now approved and
    # applied, so the header is the FULL §7.2 ScorecardRow schema in
    # dataclass declaration order (the exact key sequence ``asdict()``
    # emits), keeping the rendered JSON "columns" header truthful about
    # what each row actually contains.  This is a declared SCHEMA
    # migration of the header only: row VALUES are unchanged, and every
    # legacy key/value pair stays byte-identical to the pre-I2 surface
    # (pinned in tests/tournament/test_scorecard_golden_parity.py, whose
    # legacy-16 baseline is the literal GOLDEN_LEGACY_COLUMNS; the same
    # legacy set is pinned as LEGACY_ROW_COLUMNS in
    # tests/tournament/test_scorecard_axis_columns.py).
    # ── SignalAxis (§4.3 → §7.2) ──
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
    # ── MetaAxis (§4.4 → §7.2) ──
    "meta_probability_mean",
    "meta_probability_p10",
    "meta_brier_score",
    "meta_n_trades_scored",
    "primary_confidence_mean",
    # ── ValidityAxis (§4.5 + §4.6 → §7.2) ──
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
    # schema marker (§7.3)
    "validity_schema_version",
)

#: ``Scorecard.meta["ranking"]["method"]`` value that marks an ordering
#: produced by the real BH-FDR + DSR selection-set pass.
RANKING_METHOD_STATISTICAL = "dsr_bh_fdr_selection_set"

#: ``Scorecard.meta["ranking"]["method"]`` value for a scorecard the
#: harness emitted without any ranking.  Anything else is rejected by
#: :func:`ranking_ordering_statement`.
RANKING_METHOD_NONE = "unranked_no_trials"

#: The sentence the memo is required to print when no real ranking exists.
NO_RANKING_STATEMENT = (
    "harness produced no ranking — rows are UNORDERED and must not be "
    "presented as a leaderboard (no DSR/BH-FDR selection-set pass was run)"
)


@dataclass
class ScorecardRow:
    """One row in the tournament scorecard.

    All fields are serializable to JSON.  ``rank`` is set by
    :func:`rank_scorecard_rows` after sorting.
    """

    strategy_id: str
    symbol: str
    timeframe: str
    return_pct: float
    max_dd_pct: float
    daily_dd_breaches: int
    total_dd_breaches: int
    trade_count: int
    source: str
    cost_modeled: bool = True
    rank: int = 0
    # ── Card 82b40a95: statistical verdict fields ──
    # Populated only by :func:`ranked_scorecard_from_selection_set`.
    # Left ``None`` on unranked rows so an absent verdict is
    # distinguishable from a computed verdict of 1.0.
    dsr_pvalue: float | None = None
    fdr_qvalue: float | None = None
    bh_rejected: bool | None = None
    #: Trials in this row's own cell (the BH ``m``).
    n_trials_cell: int | None = None
    #: Trials across the whole selection set — the DSR deflation
    #: denominator.  Compare ``n_trials_selection`` against
    #: ``n_trials_cell`` to spot a verdict that was deflated too weakly.
    n_trials_selection: int | None = None

    # ── Confidence unification axis columns (spec slice I2, §7.2) ──────────
    # Every field below is NEW and defaults to ``None`` / "NOT_APPLICABLE"
    # (§7.2 + M1 :491) so existing constructors and fixtures keep working
    # unchanged — that is the entire migration story for producers.  The
    # pre-existing verdict columns ``dsr_pvalue`` and ``n_trials_cell``
    # (above) are REUSED by the §7.2.1 1:1 mapping and are deliberately
    # NOT redeclared here.  Producers (slice I3 adapters) fill these; the
    # default harness path leaves them at their defaults, which is what
    # tests/tournament/test_scorecard_golden_parity.py pins byte-for-byte
    # against the pre-I2 fixture captured at 70981ddd1cc1003184972b4472b5c
    # 014fad04e21.
    #
    # NOTE — SCORECARD_ROW_COLUMNS was deliberately NOT extended in I2:
    # that slice was additive-only (byte parity for legacy consumers, the
    # rendered "columns" header included).  The canonical header migration
    # belongs to the producer-wiring slice and has now LANDED there (card
    # bea64eb3 round-2): the header is the full 45-key tuple in dataclass
    # declaration order, matching this dataclass field-for-field.
    #
    # ── SignalAxis (§4.3) ──
    #: Last bar's unified signal score.  §4.3: ``0.0`` may be a blocked
    #: impostor — always read together with ``signal_blocked_last`` /
    #: ``signal_block_reason_last``.
    signal_final_score_last: float | None = None
    #: Mean final score over UNBLOCKED signals (§5.3: ``None`` if ALL
    #: signals were blocked; excluded signals never enter the mean).
    signal_final_score_mean_unblocked: float | None = None
    #: Diagnostic: the strategy-layer score feeding the confluence mix.
    signal_strategy_score_last: float | None = None
    #: Diagnostic: the confluence boost applied on the last signal.
    signal_confluence_boost_last: float | None = None
    #: Last signal's passed/failed gate names (mandatory companions of
    #: ``signal_final_score_last`` per §4.3).
    signal_gates_passed_last: list[str] | None = None
    signal_gates_failed_last: list[str] | None = None
    #: Was the last signal blocked?  Mandatory companion of
    #: ``signal_final_score_last`` (§4.3 grounding note).
    signal_blocked_last: bool | None = None
    #: Why the last signal was blocked (empty string allowed).
    signal_block_reason_last: str | None = None
    #: §5.3 block rate: ``len(failed) / (passed + failed)``; ``None``
    #: when no gates ran (zero denominator is ``None``, never 0.0/1.0).
    signal_block_rate: float | None = None
    #: Cell-level signal counts (§5.3 aggregation window).
    n_signals_scored: int | None = None
    n_signals_blocked: int | None = None
    #: §5.3 exclusion counts — missing-signal / missing-meta cells are
    #: excluded from the means, and the exclusion itself is counted.
    n_missing_signal: int | None = None
    n_missing_meta: int | None = None
    # ── MetaAxis (§4.4) ──
    #: Calibrated ML probability of win, aggregated to the cell.  NOT the
    #: same quantity as ``primary_confidence_mean`` (§4.4: never
    #: substitute one for the other).
    meta_probability_mean: float | None = None
    #: 10th percentile of the calibrated probability.
    meta_probability_p10: float | None = None
    #: Brier score of the meta-model over the scored trades.
    meta_brier_score: float | None = None
    #: Trades the meta-model actually scored (denominator of the mean).
    meta_n_trades_scored: int | None = None
    #: The primary model's opinion of its own trade — distinct from
    #: ``meta_probability_mean``.
    primary_confidence_mean: float | None = None
    # ── ValidityAxis (§4.5 + §4.6) ──
    #: PBO value (higher-is-WORSE); ``None`` = PBO absent, explained by
    #: ``pbo_absent_cause`` — never zero-filled (§5.1).
    pbo_value: float | None = None
    #: CSCV confidence interval bounds (PBOScore only; ``None`` under CPCV).
    pbo_ci_lower: float | None = None
    pbo_ci_upper: float | None = None
    #: §5.2 tier vocabulary (M2: typed ``TierLabel``, not ``str``).
    pbo_tier: TierLabel = NOT_APPLICABLE
    #: §4.6d — why ``pbo_value`` is ``None``; "PBO_PRESENT" while a value
    #: exists (a ``None`` value with "PBO_PRESENT" is a producer bug).
    pbo_absent_cause: str = "PBO_PRESENT"
    #: Which validity producer produced this study (M2: typed
    #: ``ValiditySource``: "cscv" | "cpcv" | NOT_APPLICABLE).
    validity_source: ValiditySource = NOT_APPLICABLE
    #: §4.6c — CPCVDSRScore.dsr (a DSR *value* is not a p-value; the
    #: pre-existing ``dsr_pvalue`` column above is a separate quantity).
    dsr_value: float | None = None
    #: Is ``dsr_value`` a measurement?  ``None`` = "no DSR adjudication
    #: has been attached to this row yet" (the legacy / unwired default) —
    #: deliberately distinct from ``False`` ("adjudicated: not computed").
    #: Row-level ``None`` is never auto-derived: the M4 auto-derivation in
    #: :class:`scoring.unified_score.ValidityAxis` runs at the producer,
    #: and this column only records what the producer attached.
    dsr_computed: bool | None = None
    #: Guard for the REUSED ``dsr_pvalue`` column: does that p-value come
    #: from a real computation (``True``), an explicit "not computed"
    #: adjudication (``False``), or has nothing been attached yet
    #: (``None``)?  The legacy 1.0-sentinel classification
    #: (:func:`scoring.unified_score.classify_dsr_pvalue`) is the producer's
    #: source of truth; this column never re-derives it.
    dsr_pvalue_computed: bool | None = None
    #: CPCV path count behind the validity study.
    cpcv_n_paths: int | None = None
    #: Schema marker for memo rendering (§7.3 legacy banner).  "0" = the
    #: legacy row shape, never inferred; producers bump it when they start
    #: attaching axis data.
    validity_schema_version: str = "0"

    @property
    def is_statistically_ranked(self) -> bool:
        """True iff this row carries a real DSR/BH-FDR verdict."""
        return self.dsr_pvalue is not None and self.fdr_qvalue is not None

    def to_dict(self) -> dict:
        d = asdict(self)
        return d


@dataclass
class Scorecard:
    """Ranked, ordered collection of ScorecardRows with optional metadata."""

    rows: list[ScorecardRow]
    meta: dict = field(default_factory=dict)

    def __iter__(self) -> Iterable[ScorecardRow]:  # type: ignore[override]
        return iter(self.rows)

    def __len__(self) -> int:
        return len(self.rows)

    def __getitem__(self, idx: int) -> ScorecardRow:
        return self.rows[idx]


# ── Equity curve + FTMO metric computation ───────────────────────────────────


@dataclass
class _EquitySnapshot:
    """Trade-level equity snapshot used for daily-DD bookkeeping."""

    bar_index: int
    date: date
    delta_fraction: float  # realized fraction of equity at that point


def _build_equity_curve(
    starting_equity: float,
    trades: list[dict],
    dates: list[str],
    trade_entry_bars: list[int],
) -> list[tuple[date, float]]:
    """Build a date -> equity mapping.

    Returns one entry per date with closed trades; entry equity for each
    day is the cumulative equity from previous days.  Empty days are
    omitted (caller treats gaps as carry-forward).
    """
    # Trade order: walks in bar-index order, but we don't strictly rely on it
    # for the date grouping — we group by the trade's ENTRY date instead.
    by_date: dict[date, float] = {}
    for trade, entry_bar in zip(trades, trade_entry_bars, strict=True):
        d = date.fromisoformat(dates[entry_bar])
        by_date[d] = by_date.get(d, 0.0) + trade["pnl_fraction"]

    equity = starting_equity
    curve: list[tuple[date, float]] = []
    for d in sorted(by_date):
        equity = equity * (1.0 + by_date[d])
        curve.append((d, equity))
    return curve


def _max_drawdown_pct(curve: list[tuple[date, float]]) -> float:
    """Peak-to-trough max drawdown as a percentage of starting equity.

    For the skeleton, starting equity is normalized to 1.0 and curve values
    are floats; the returned ``max_dd_pct`` is on the same scale as
    ``FTMO_TOTAL_DD_LIMIT_PCT * 100`` (= 10.0).  A curve that never trades
    is 0.0.
    """
    if not curve:
        return 0.0
    peak = curve[0][1]
    max_dd = 0.0
    for _, equity in curve:
        if equity > peak:
            peak = equity
        dd = (peak - equity) / peak if peak > 0 else 0.0
        if dd > max_dd:
            max_dd = dd
    return max_dd * 100.0


def _daily_dd_breach_counts(
    curve: list[tuple[date, float]],
    daily_limit_pct: float,
    total_limit_pct: float,
    starting_equity: float = 1.0,
) -> tuple[int, int]:
    """Count distinct trading days where intra-day DD crossed the limits.

    Per-day equity is approximated as end-of-day equity (skeleton caveat:
    intraday equity snapshots are out of scope for this card and form the
    second decomposition card).  A "breach" day is one whose equity
    decline from prior day's equity (or starting equity, day 1) exceeded
    the threshold.  Days are counted by calendar date, NOT by bar — a
    single large gap is one breach, not many.

    ``starting_equity`` defaults to 1.0 (curve-normalized baseline).
    Callers that pre-scale the curve (e.g. by passing a non-1.0 account
    baseline) MUST pass the matching starting equity so day 1's
    comparison uses the correct baseline — otherwise a 4% loss on day 1
    of a 10000.0-baseline curve is silently mis-counted as a 0% drop.
    """
    if not curve:
        return 0, 0

    daily_breaches = 0
    total_breaches = 0
    # Day 1 is compared against starting equity (baseline).  Day N+1 is
    # compared against day N's end-of-day equity (track prior day's
    # close unconditionally — both gain and loss days update the
    # baseline, otherwise a loss streak would overstate day-2's drop).
    prev_equity = starting_equity
    for _, equity in curve:
        if prev_equity > 0:
            day_dd_pct = (prev_equity - equity) / prev_equity * 100.0
            if day_dd_pct >= daily_limit_pct:
                daily_breaches += 1
        prev_equity = equity

    # Total-DD breach: sweep the curve again, counting distinct dates
    # whose trough crossed 10%.
    peak = curve[0][1]
    breached_dates: set[date] = set()
    for d, equity in curve:
        if equity > peak:
            peak = equity
        if peak <= 0:
            continue
        if (peak - equity) / peak * 100.0 >= total_limit_pct:
            breached_dates.add(d)
    total_breaches = len(breached_dates)

    return daily_breaches, total_breaches


def build_scorecard_row(
    *,
    strategy_id: str,
    symbol: str,
    timeframe: str,
    starting_equity: float,
    trades: list[dict],
    dates: list[str],
    trade_entry_bars: list[int],
    source: str,
) -> ScorecardRow:
    """Compute one row's metrics from the trade list.

    ``trade_entry_bars[i]`` is the bar index where trade ``i`` was opened;
    ``dates[bar_idx]`` is the ISO date string for that bar.  Both are
    produced by ``tournament.harness._simulate_trades`` and
    ``tournament.harness._extract_signals_from_strategy``.

    Card c0f284b8: the row carries ``cost_modeled``, and it is FAIL-CLOSED.
    It is ``True`` only when ``trades`` is non-empty AND every trade positively
    proves its cost was applied (``cost_modeled=True`` on the trade dict).  A
    trade that could not be costed (no cost model supplied, or an unsizable
    position), a trade dict predating the flag, and the 0-trade case all yield
    ``False`` — we never assume costs were modeled.  Rows with ``False`` are
    excluded from verdict-grade ranking by
    :func:`tournament.harness.row_is_cost_modeled`.
    """
    # Cost provenance (card c0f284b8): a row is verdict-grade only when every
    # trade in it carried a modeled cost, AND it traded at all.
    #
    # Rin iter-1 LOW (fail-open defaults + all([])): a 0-trade row used to come
    # out True via all([]), and a trade dict missing the key defaulted to True.
    # Both are optimistic guesses about costs we never actually observed.  Now
    # it is fail-closed: no trades, or any trade whose provenance is absent,
    # means NOT cost-modeled -- so it cannot enter a verdict ranking.
    cost_modeled = bool(trades) and all(
        t.get("cost_modeled", False) for t in trades
    )

    # Edge case 4: 0 trades.  Still emit a valid row with zeros.
    if not trades:
        return ScorecardRow(
            strategy_id=strategy_id,
            symbol=symbol,
            timeframe=timeframe,
            return_pct=0.0,
            max_dd_pct=0.0,
            daily_dd_breaches=0,
            total_dd_breaches=0,
            trade_count=0,
            source=source,
            cost_modeled=cost_modeled,
        )

    daily_limit = _ftmo_daily_dd_pct()
    total_limit = _ftmo_total_dd_pct()

    # Trade P&L compounds on top of starting equity.
    starting = float(starting_equity) if starting_equity > 0 else 1.0
    final_equity = starting
    for trade in trades:
        final_equity *= 1.0 + float(trade.get("pnl_fraction", 0.0))
    return_pct = (final_equity / starting - 1.0) * 100.0

    # Equity curve + DD metrics
    curve = _build_equity_curve(starting, trades, dates, trade_entry_bars)
    max_dd_pct = _max_drawdown_pct(curve)
    daily_breaches, total_breaches = _daily_dd_breach_counts(
        curve,
        daily_limit_pct=daily_limit,
        total_limit_pct=total_limit,
        starting_equity=starting,
    )

    return ScorecardRow(
        strategy_id=strategy_id,
        symbol=symbol,
        timeframe=timeframe,
        return_pct=round(return_pct, 4),
        max_dd_pct=round(max_dd_pct, 4),
        daily_dd_breaches=int(daily_breaches),
        total_dd_breaches=int(total_breaches),
        trade_count=len(trades),
        source=source,
        cost_modeled=cost_modeled,
    )


# ── Ranking ──────────────────────────────────────────────────────────────────


def rank_scorecard_rows(rows: list[ScorecardRow]) -> Scorecard:
    """Sort and assign 1-based rank.  Deterministic tie-breaking.

    .. deprecated::
        Sprint C 1b.3 (card cc90a6b6) removed this raw-return sort in
        favour of Benjamini-Hochberg FDR on per-trial return series.
        See :mod:`forex_bot.factory.risk_adjusted_ranking`.  This
        function is now a loud-failure shim that raises
        :exc:`forex_bot.factory.risk_adjusted_ranking.RawReturnSortRemoved`
        so silent regressions are caught.  Callers must migrate to
        :func:`forex_bot.factory.risk_adjusted_ranking.rank_candidates_by_trial_returns`
        or the ``TrialReturnStore`` bridge
        :func:`forex_bot.factory.risk_adjusted_ranking.rank_from_trial_return_store`.

    The previous sort keys (return_pct DESC, trade_count DESC,
    strategy_id ASC) implemented *selection-on-the-maximum* under
    multiple testing — a procedure that, under the crypto factory's
    10k+ Optuna trials per sweep, silently promoted the best noise
    sample.  BH-FDR on per-trial return series is the correct
    replacement.

    Sort keys that **were** used (descending unless marked):
        1. ``return_pct`` (DESC) — primary quality metric
        2. ``trade_count`` (DESC) — more trades = higher confidence
        3. ``strategy_id`` (ASC) — final, deterministic by name
    """
    # Sprint C 1b.3 (card cc90a6b6): raw-return sort is removed.
    # Raise loud so the existing tournament harness / CLI cannot
    # silently keep using a metric the BH-FDR ranker replaced.
    from forex_bot.factory.risk_adjusted_ranking import (  # late-import to avoid cycle
        RawReturnSortRemoved,
    )

    raise RawReturnSortRemoved(
        "rank_scorecard_rows is removed (Sprint C 1b.3 / card cc90a6b6). "
        "Migrate to forex_bot.factory.risk_adjusted_ranking."
    )


# ── Card 82b40a95: selection-set ranking + memo guard ──────────────────────


def ranked_scorecard_from_selection_set(
    ranking: "SelectionSetRanking",
    *,
    rows_by_candidate_id: dict[str, "ScorecardRow"] | None = None,
    meta: dict | None = None,
) -> Scorecard:
    """Build a *verdict-grade* ranked :class:`Scorecard` from a selection set.

    This is the only sanctioned way for the tournament path to present an
    ordering.  It consumes a
    :class:`~forex_bot.factory.risk_adjusted_ranking.SelectionSetRanking`
    (BH-FDR ordering plus DSR deflation) and:

    * orders rows by **deflated significance**, never by ``return_pct``;
    * stamps each row with its DSR p-value, BH q-value, and both trial
      counts (per-cell and selection-set-wide);
    * records the ordering provenance in ``meta["ranking"]`` so the memo
      tooling can prove the order was not hand-rolled.

    Parameters
    ----------
    ranking
        The whole-selection-set result.
    rows_by_candidate_id
        Optional ``candidate_id -> ScorecardRow`` map from the harness's
        backtest run.  When a candidate has no row, a placeholder row is
        synthesised with ``source="selection_set_statistical_only"`` and
        zeroed performance columns — the ``source`` marker is the signal
        that its performance was **not** backtested, so it cannot be
        mistaken for a measured return of 0%.
    meta
        Optional extra metadata merged under ``meta``.

    Returns
    -------
    Scorecard
        Ranked rows (1-based) with the statistical verdict columns set
        and ``meta["ranking"]["method"] == RANKING_METHOD_STATISTICAL``.
    """
    rows_by_candidate_id = rows_by_candidate_id or {}

    # Candidate ids are only unique WITHIN a cell by default ("trial_0"
    # is generated positionally per cell).  Two cells would otherwise
    # render two different candidates under one identical label, and a
    # memo reader would read them as the same row.  Qualify the label
    # whenever the set actually contains a collision.
    all_ids = [s.candidate_id for s in ranking.all_scores()]
    id_counts: dict[str, int] = {}
    for cid in all_ids:
        id_counts[cid] = id_counts.get(cid, 0) + 1
    qualified_ids = {cid for cid, n in id_counts.items() if n > 1}

    ordered: list[ScorecardRow] = []
    for pos, score in enumerate(ranking.by_discovery(), start=1):
        base = rows_by_candidate_id.get(score.candidate_id)
        if base is None:
            archetype, pair, timeframe = score.cell_key
            label = score.candidate_id
            if score.candidate_id in qualified_ids:
                label = f"{archetype}|{pair}|{timeframe}|{score.candidate_id}"
            base = ScorecardRow(
                strategy_id=label or archetype,
                symbol=pair,
                timeframe=timeframe,
                return_pct=0.0,
                max_dd_pct=0.0,
                daily_dd_breaches=0,
                total_dd_breaches=0,
                trade_count=0,
                source="selection_set_statistical_only",
                cost_modeled=False,
            )
        ordered.append(
            # Rin iter-1 LOW-2: copy the caller's row rather than stamping
            # the verdict onto it in place.  Mutating a caller-owned object
            # means the same ScorecardRow suddenly carries a rank it never
            # had, in every other scorecard that row is also referenced
            # from.
            replace(
                base,
                rank=pos,
                dsr_pvalue=float(score.dsr_pvalue),
                fdr_qvalue=float(score.q_value),
                bh_rejected=bool(score.bh_rejected),
                n_trials_cell=int(score.n_trials_cell),
                n_trials_selection=int(score.n_trials_selection),
            )
        )

    payload_meta: dict = dict(meta or {})
    payload_meta["ranking"] = {
        "method": RANKING_METHOD_STATISTICAL,
        "n_trials": int(ranking.n_trials),
        "n_cells": int(ranking.n_cells),
        "n_candidates": int(ranking.n_candidates),
        "n_discoveries": int(ranking.n_discoveries),
        "alpha": float(ranking.alpha),
        "order_key": (
            "is_discovery desc, dsr_pvalue asc, fdr_qvalue asc, "
            "candidate_id asc"
        ),
    }
    return Scorecard(rows=ordered, meta=payload_meta)


# ── Card bea64eb3 (slice I3): ValidationVerdict → §7.2 axis columns ─────────


def row_with_validation_verdict(
    row: ScorecardRow,
    verdict: "ValidationVerdict",
) -> ScorecardRow:
    """Stamp a :class:`ValidationVerdict`'s validity axes onto a COPY of ``row``.

    Slice I3 wiring (spec §7.1: adapter → ScorecardRow §7.2 fields).  The
    verdict → column mapping is single-sourced in
    :func:`scoring.unified_score.verdict_validity_columns`; sentinel rules
    §5.1 apply end-to-end (absent PBO keeps ``None`` with a routed
    ``pbo_absent_cause``; nothing is zero-filled; the legacy
    ``dsr_pvalue == 1.0`` sentinel stamps ``dsr_pvalue_computed=False``
    per §8 M4) and ``validity_schema_version`` becomes ``"1.0"`` — a
    producer attached axis data (§8 M2).

    Guarantees:

    * the input row is NOT mutated (``replace()`` copy — the Rin LOW-2
      lesson from card 82b40a95: callers may share row objects);
    * an attested verdict is never overwritten: rows where
      ``is_statistically_ranked`` is True are refused — the BH-FDR
      selection-set verdict is the ranking authority (§6.1), so wire the
      axes BEFORE ranking (``ranked_scorecard_from_selection_set`` carries
      stamped rows through its ``replace()`` intact), never after;
    * only live ``ScorecardRow`` field names are written — adapter/
      dataclass drift raises here instead of silently dropping or
      inventing columns.
    """
    columns = verdict_validity_columns(verdict)
    unknown = sorted(set(columns) - {f.name for f in dc_fields(ScorecardRow)})
    if unknown:
        raise ValueError(f"verdict adapter emitted non-schema columns: {unknown}")
    if row.is_statistically_ranked:
        raise ValueError(
            f"refusing to stamp verdict axes onto an attested row "
            f"({row.strategy_id!r} carries a BH-FDR verdict — rank the "
            "stamped rows, do not stamp ranked rows)"
        )
    return replace(row, **columns)


def ranking_ordering_statement(scorecard: Scorecard) -> str:
    """Return a sentence describing — or refusing — this scorecard's order.

    Card 82b40a95 scope item 3: the memo tooling must **refuse to present
    a hand-rolled ordering**.  A scorecard may only describe itself as
    ranked when :func:`ranked_scorecard_from_selection_set` produced it —
    i.e. ``meta["ranking"]["method"]`` is
    :data:`RANKING_METHOD_STATISTICAL` AND every row carries a
    statistical verdict AND ranks are actually assigned.  The standalone
    single-window harness, a scorecard hand-built by a caller, and rows
    left at ``rank=0`` all return :data:`NO_RANKING_STATEMENT`.

    Scope of the guarantee (Rin iter-1 MEDIUM): this is an *attestation*
    check, not a security boundary.  It refuses an ordering that nobody
    can substantiate — an unranked set, or one sorted by ``return_pct``
    with ranks stamped on by hand.  It cannot defend against a caller that
    deliberately forges the provenance dict AND stamps verdict columns on
    its rows; an in-process caller can always do that.  The check makes
    the unattested case fail loud and impossible to miss in a memo; it is
    not, and is not claimed to be, tamper-proof.
    """
    ranking_meta = (scorecard.meta or {}).get("ranking")
    if not isinstance(ranking_meta, dict):
        return NO_RANKING_STATEMENT
    if ranking_meta.get("method") != RANKING_METHOD_STATISTICAL:
        return NO_RANKING_STATEMENT
    if not scorecard.rows:
        return NO_RANKING_STATEMENT
    if not all(row.is_statistically_ranked for row in scorecard.rows):
        return NO_RANKING_STATEMENT
    if all(row.rank <= 0 for row in scorecard.rows):
        return NO_RANKING_STATEMENT

    n_trials = ranking_meta.get("n_trials")
    n_discoveries = ranking_meta.get("n_discoveries")
    return (
        f"ranked by DSR + BH-FDR over N={n_trials} trials "
        f"({n_discoveries} discoveries) — "
        f"{ranking_meta.get('order_key', 'unknown order')}"
    )


# ── Renderers ────────────────────────────────────────────────────────────────


def render_console_table(scorecard: Scorecard) -> str:
    """Format the scorecard as a tabulate-friendly list-of-lists.

    Falls back to a hand-rolled ASCII table when ``tabulate`` is not
    installed (the project's CI may not have it).  Tests pass the rendered
    output to ``tabulate.tabulate`` themselves.

    Card 82b40a95: an unranked row (``rank == 0``) renders its rank cell
    as ``—`` rather than ``#0``.  ``#0`` reads like "top of the
    leaderboard" and is exactly the hand-rolled-ordering illusion the
    card forbids; the dash says "this row has no position", and the
    DSR/FDR columns appear only when a real selection-set pass produced
    verdicts, so the single-window console output is byte-identical to
    before.
    """
    stat_columns = any(row.is_statistically_ranked for row in scorecard.rows)
    headers = ["Rank", "Strategy", "Sym", "TF", "Return%", "MaxDD%", "DailyBreaches", "TotalBreaches", "Trades"]
    if stat_columns:
        headers += ["DSR-p", "FDR-q", "Ncell", "Nset"]
    body = []
    for row in scorecard.rows:
        cells = [
            f"#{row.rank}" if row.rank > 0 else "—",
            row.strategy_id,
            row.symbol,
            row.timeframe,
            f"{row.return_pct:+.2f}",
            f"{row.max_dd_pct:.2f}",
            row.daily_dd_breaches,
            row.total_dd_breaches,
            row.trade_count,
        ]
        if stat_columns:
            cells += [
                f"{row.dsr_pvalue:.4f}" if row.dsr_pvalue is not None else "—",
                f"{row.fdr_qvalue:.4f}" if row.fdr_qvalue is not None else "—",
                str(row.n_trials_cell) if row.n_trials_cell is not None else "—",
                str(row.n_trials_selection) if row.n_trials_selection is not None else "—",
            ]
        body.append(cells)
    return _format_table(headers, body)


def _format_table(headers: list[str], rows: list[list]) -> str:
    """Format a small ASCII table.

    Used both as the fall-back for ``render_console_table`` (when
    ``tabulate`` is unavailable) and as the deterministic console
    representation in tests (no dependency on tabulate).
    """
    try:
        import tabulate  # noqa: PLC0415 — late import keeps module import cheap

        return tabulate.tabulate(rows, headers=headers, tablefmt="github", numalign="right")
    except ImportError:
        # Pure-stdlib fallback.  Column widths are computed from headers +
        # values (truncated at the right of negative numbers — no padding
        # surprises between Python str() and numeric formatting).
        widths = [len(h) for h in headers]
        for row in rows:
            for i, cell in enumerate(row):
                widths[i] = max(widths[i], len(str(cell)))
        sep = "| " + " | ".join("-" * w for w in widths) + " |"
        out = [sep]
        out.append("| " + " | ".join(h.ljust(widths[i]) for i, h in enumerate(headers)) + " |")
        out.append(sep)
        for row in rows:
            out.append(
                "| "
                + " | ".join(str(c).ljust(widths[i]) for i, c in enumerate(row))
                + " |"
            )
        out.append(sep)
        return "\n".join(out)


def render_scorecard_json(
    scorecard: Scorecard,
    *,
    include_meta: bool = True,
) -> str:
    """Render the scorecard as a JSON string (sorted keys, indent=2).

    Each row includes the rank and every column from
    :data:`SCORECARD_ROW_COLUMNS` plus ``rank``.  Metadata (run_meta +
    harness window meta) is emitted under the ``meta`` key when
    ``include_meta`` is True.
    """
    payload: dict = {
        # Card 82b40a95: ``rank`` moved INTO SCORECARD_ROW_COLUMNS (it is
        # part of the verdict schema now), so appending it again here would
        # emit a duplicated header.
        "columns": list(SCORECARD_ROW_COLUMNS),
        "rows": [row.to_dict() for row in scorecard.rows],
    }
    if include_meta:
        meta_out = dict(scorecard.meta or {})
        # Card 82b40a95 scope item 3: the memo tooling must be able to
        # tell a real ranking from a hand-rolled one without guessing.
        # Shipping the statement inside the JSON makes the refusal
        # travel with the artifact instead of living only in stdout.
        meta_out["ranking_statement"] = ranking_ordering_statement(scorecard)
        payload["meta"] = meta_out
    return json.dumps(payload, indent=2, sort_keys=True, default=str)
