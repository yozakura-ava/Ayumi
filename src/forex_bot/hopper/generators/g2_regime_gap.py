"""G2 — Regime-Gap Finder (Wave 1).

Reads per-strategy regime profit-factor rows (``strategy``, ``regime``,
``pf``, ``trades``) and emits a brief whenever a regime has NO strategy with
``pf > 1.2`` AND ``trades >= 30``. Emits only — promotion is the scorer's
job, and in Wave 1 the promotion gate is closed (calibration mode).

Frequency when wired to cron: nightly (``hopper-regime-gap-nightly``).
"""

from __future__ import annotations

import datetime as _dt
import re
import uuid
from dataclasses import dataclass
from typing import Iterable, Sequence

from forex_bot.hopper.brief_schema import lint_brief

PF_THRESHOLD = 1.2
MIN_TRADES = 30

_HEADER = """# Hopper Brief: {name}

**UUID:** {uuid}
**Source generator:** G2
**Generated at:** {now}
**Kill-date trigger:** trigger: date >= {kill_date}
**Initial score:** {score:.2f}
"""

_BODY = """
## HYPOTHESIS
Regime **{regime}** has no strategy with profit factor > {pf_thr} over at least
{min_trades} trades — the field is {status}. A strategy archetype explicitly
built for {regime} conditions (per-strategy regime PF table shows the gap)
should capture edge that trend-native strategies systematically give back.

## MECHANISM
- {regime} price action mean-reverts around short-horizon anchors rather than trending.
- Existing registered strategies apply trend-native entry gates that are inactive or inverted-edge in {regime}.
- A regime-filtered mean-reversion entry (Bollinger/RSI family, gated to {regime} only) converts the inverted edge into positive expectancy.
- Tight session/volatility bounds cap tail risk that pure mean-reversion carries.

## TIMEFRAME ARBITRAGE
M15 signal generation on H1 regime classification: regime state changes slowly
(H1+), while entry micro-structure resolves on M15 — slower regime layer is
the informational edge, faster layer is execution.

## EVIDENCE OUTSIDE BACKTEST
- Regime-conditioned mean reversion is a documented effect in equity-index and FX literature (e.g. short-horizon reversal conditional on volatility state, (2018) style studies); see also internal regime validation reports in docs/factory/.
- {evidence_note}

## ALTERNATIVE EXPLANATIONS
- The gap may be a sample-size artifact: {regime} windows may be rare in the evaluation sample, so PF estimates are noisy rather than absent.
- Cost model may overcharge {regime} strategies (wider effective spreads in those windows), making a real edge look negative.

## KILL CRITERIA
- Forward-test PF < 1.0 after {min_trades} live/demo trades.
- Regime classifier accuracy on {regime} windows < 70% rolling 60d.
- Drawdown on this strategy > 6% in any rolling 30d window.

## RAW-MATERIAL PROVENANCE
- Regime PF rows supplied by caller; see G2 scan evidence: {provenance}
- Design: docs/roadmaps/strategy-factory/rd-hopper-engine-design.md §4 G2.

## PROPOSED TUNING / VARIANT
- Start from the bb_rsi_reversion family; add hard regime gate (trade only
  when rolling regime == {regime}); keep production spread-cost defaults.

## SUGGESTED OWNER LANE
{lane}

## INITIAL CONTAINMENT
Does NOT touch production; quarantined in the hopper until score >= 0.65 OR
explicit human gate. Calibration mode (Wave 1) forbids auto-promotion.
"""


@dataclass
class RegimeGap:
    regime: str
    best_pf: float
    best_trades: int
    status: str  # "empty" | "below-threshold"


def find_regime_gaps(
    rows: Iterable[dict],
) -> list[RegimeGap]:
    """rows: dicts with keys strategy, regime, pf, trades."""
    by_regime: dict[str, list[dict]] = {}
    for r in rows:
        by_regime.setdefault(str(r["regime"]), []).append(r)
    gaps: list[RegimeGap] = []
    for regime, rrows in sorted(by_regime.items()):
        qualifying = [
            r for r in rrows if float(r["pf"]) > PF_THRESHOLD and int(r["trades"]) >= MIN_TRADES
        ]
        if qualifying:
            continue
        best = max(rrows, key=lambda r: float(r["pf"]))
        status = "empty" if not rrows else "below-threshold"
        gaps.append(
            RegimeGap(
                regime=regime,
                best_pf=float(best["pf"]),
                best_trades=int(best["trades"]),
                status=status,
            )
        )
    return gaps


class RegimeGapFinder:
    """G2 generator: scan regime PF rows, emit linted briefs for gaps."""

    name = "G2"
    slug = "regime-gap"

    def emit_briefs(
        self,
        rows: Sequence[dict],
        *,
        provenance: str,
        now: _dt.datetime | None = None,
        known_slugs: set[str] | None = None,
        write_dir: str | None = None,
    ) -> list[tuple[str, str]]:
        """Return list of (brief_name, brief_text); optionally write to write_dir."""
        now = now or _dt.datetime.now(_dt.timezone.utc)
        known_slugs = known_slugs or set()
        out: list[tuple[str, str]] = []
        for gap in find_regime_gaps(rows):
            slug = re.sub(r"[^a-z0-9]+", "-", gap.regime.lower()).strip("-")
            name = f"{self.slug}-{slug}.md"
            if name in known_slugs:
                continue  # one open brief per regime gap
            regime_key = gap.regime
            text = _HEADER.format(
                name=f"Regime gap: {gap.regime}",
                uuid=uuid.uuid4(),
                now=now.isoformat(timespec="seconds"),
                kill_date=(now + _dt.timedelta(days=120)).date().isoformat(),
                score=0.50,
            ) + _BODY.format(
                regime=regime_key,
                pf_thr=PF_THRESHOLD,
                min_trades=MIN_TRADES,
                status=gap.status,
                best_pf=f"{gap.best_pf:.2f}",
                best_trades=gap.best_trades,
                evidence_note=(
                    "Internal regime-validation reports (docs/factory/) corroborate the regime split."
                ),
                provenance=provenance,
                lane="strategy",
            )
            lint_brief(text, name=name)  # never emit a brief that fails its own lint
            if write_dir:
                import pathlib

                pathlib.Path(write_dir).mkdir(parents=True, exist_ok=True)
                (pathlib.Path(write_dir) / name).write_text(text, encoding="utf-8")
            out.append((name, text))
        return out
