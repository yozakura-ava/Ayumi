"""G3-lite — Confluence-mining brief generator (card 64695902).

Memo §4 G-batch 3 (RSI charter,
``docs/audits/ayumi-hopper-design-review-2026-11.md``): emits §5.1-linted
confluence-mining briefs whose ``FEATURE VOCAB`` fenced JSON block carries
the pinned feature vocabulary (:mod:`forex_bot.hopper.feature_vocab`),
joinable to ``ConfidenceLearner.feature_names``. Family dedupe
(dc-rsi/kz-adx/sq-vol) runs at emit time against recent + in-batch briefs —
the not-yet-existing Pearson orthogonality matrix (roadmap K6) is replaced
by the family rule: within a dedupe window, one brief per family.

Zero production wiring (AC4): nothing here touches ``forex_bot.confidence``
or any live engine; emission is pure text plus an optional caller-provided
``write_dir``. Emitted briefs carry ``H1 … Hypothesis`` headings so the G1a
Edge adapter (``parse_edge_brief``) reads them like any other Edge brief —
reuse, not duplication.
"""

from __future__ import annotations

import datetime as _dt
import json
import pathlib
import re
import uuid
from dataclasses import dataclass
from typing import Any, Iterable, Sequence

from forex_bot.hopper.brief_schema import lint_brief
from forex_bot.hopper.feature_vocab import (
    FEATURE_VOCAB_KEY,
    PINNED_VOCAB,
    dedupe_by_family,
    family_of,
    parse_iso_ts,
    validate_feature_vocab,
)

#: Default dedupe window: emitted briefs of one family may not coexist
#: within it (the family-level stand-in for the Pearson < 0.7 gate, K6).
DEFAULT_DEDUPE_WINDOW = _dt.timedelta(days=7)

_KILL_DAYS = 120


@dataclass
class ConfluenceCandidate:
    """One mined confluence candidate to brief (inputs are caller-supplied).

    ``feature_vocab`` must carry exactly the pinned vocabulary
    (:data:`forex_bot.hopper.feature_vocab.PINNED_VOCAB`) — it is validated
    before any emission, so a candidate outside the confidence engine's
    vocabulary can never become a brief.
    """

    family: str  # dc-rsi | kz-adx | sq-vol (normalized via family_of)
    variant: str  # distinct token, e.g. "m15-dc20"
    symbol: str
    timeframe: str
    confirming_tfs: str  # slower timeframe(s) doing the confirming
    entry_logic: str  # one-sentence causal entry description
    tuned_axis: str  # tuning axis summary for PROPOSED TUNING
    evidence: str  # evidence-outside-backtest note
    feature_vocab: dict[str, Any]  # pinned vocabulary values
    lane: str = "strategy"
    initial_score: float = 0.50


_HEADER = """# Confluence Hypothesis: {title}

**UUID:** {uuid}
**Source generator:** G3
**Generated at:** {now}
**Kill-date trigger:** trigger: date >= {kill_date}
**Initial score:** {score:.2f}
"""

_BODY = """
## HYPOTHESIS
{symbol} {timeframe} signals gain edge when confirmed by {confirming_tfs}
confluence.

{entry_logic}

The {family} family claim is cross-strategy agreement measured in the
confidence engine's confluence vocabulary (agreeing counts,
cross_type_agreement, confluence_score): cross-type agreement converts
single-strategy noise into stackable edge.

## MECHANISM
- The entry layer ({timeframe}) fires only while the confirming layer
  ({confirming_tfs}) agrees in direction, so both layers must agree before
  any order is placed.
- Cross-type agreement (different strategy archetypes pointing the same way)
  is the informational event; single-type agreement is discounted.
- Confluence enters the confidence learner as pinned feature slugs
  (agreeing_strategies_count, agreeing_types, cross_type_agreement,
  confluence_score), not as a hand-tuned weight.

## TIMEFRAME ARBITRAGE
{timeframe} entry micro-structure vs {confirming_tfs} confirmation: the
slower layer carries the regime information, the faster layer times
execution — slower-layer agreement is the informational edge.

## EVIDENCE OUTSIDE BACKTEST
- {evidence}
- Wave-5/6 confluence families (dc-rsi/kz-adx/sq-vol) were mined and
  stage-tested manually (data/bqes2/ wave-5/6 confluence runs); this brief
  carries the same mined vocabulary in machine-readable form.

## ALTERNATIVE EXPLANATIONS
- Same-family correlation: another {family} brief would measure nearly the
  same underlying signal, so family dedupe (one brief per family per
  window) replaces the deferred Pearson orthogonality gate (roadmap K6).
- Apparent confluence may be common-cause (both layers reacting to the same
  volatility burst) rather than independent confirmation.

## KILL CRITERIA
- Forward-test PF < 1.0 after 30 trades, or trade count below the
  2-3 trades/window go/no-go floor.
- Rolling 60d cross_type_agreement rate < 0.20 (confluence too rare to
  matter).
Kill trigger line: `trigger: date >= {kill_date} OR forward_test_trade_count < 20`

## RAW-MATERIAL PROVENANCE
- {provenance}
- Vocabulary pin: forex_bot/hopper/feature_vocab.py PINNED_VOCAB (mirrored
  from src/forex_bot/confidence/confluence.py ConfluenceResult).

## PROPOSED TUNING / VARIANT
- {tuned_axis}
- Variant token: {variant}.

## SUGGESTED OWNER LANE
{lane}

## INITIAL CONTAINMENT
Does NOT touch production; quarantined in the hopper until score >= 0.65 OR
explicit human gate. Calibration mode (Wave 1) forbids auto-promotion.

## FEATURE VOCAB
```json
{vocab_json}
```
"""


def _slug_token(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")


class G3ConfluenceLite:
    """G3 generator: linted confluence-mining briefs with pinned vocab."""

    name = "G3"
    slug = "confluence-lite"

    def emit_briefs(
        self,
        candidates: Sequence[ConfluenceCandidate],
        *,
        provenance: str,
        now: _dt.datetime | None = None,
        known_slugs: set[str] | None = None,
        recent: Iterable[tuple[str, str]] = (),
        window: _dt.timedelta = DEFAULT_DEDUPE_WINDOW,
        write_dir: str | None = None,
    ) -> list[tuple[str, str]]:
        """Return ``(brief_name, brief_text)`` pairs; optionally write files.

        Family dedupe (AC3): every candidate is family-checked against
        *recent* (already-open briefs as ``(name, generated_at ISO)`` pairs)
        and against earlier candidates in the same batch; a second
        same-family brief within *window* is skipped. ``known_slugs`` skips
        exact re-emits (one open brief per slug), G2-style. Invalid vocab
        fails loud before any emission (no partial output).
        """
        now = now or _dt.datetime.now(_dt.timezone.utc)
        if now.tzinfo is None:
            now = now.replace(tzinfo=_dt.timezone.utc)
        known_slugs = known_slugs or set()
        iso = now.isoformat(timespec="seconds")
        cand_ts = parse_iso_ts(iso)
        kill_date = (now + _dt.timedelta(days=_KILL_DAYS)).date().isoformat()
        emitted: list[tuple[str, str]] = []
        batch: list[tuple[str, str]] = []
        for cand in candidates:
            vocab = dict(cand.feature_vocab)
            validate_feature_vocab(vocab)  # fail loud BEFORE any emission
            fam = family_of(cand.family)
            name = f"{fam}-{self.slug}-{_slug_token(cand.variant)}.md"
            if name in known_slugs:
                continue  # one open brief per slug
            decisions = dedupe_by_family([*recent, *batch, (name, iso)], window=window)
            mine = next(
                (
                    d
                    for d in decisions
                    if d.name == name and d.generated_at == cand_ts
                ),
                None,
            )
            if mine is None or not mine.kept:
                continue  # duplicate-family within window (AC3)
            vocab_json = json.dumps(
                {FEATURE_VOCAB_KEY: {slug: vocab[slug] for slug in PINNED_VOCAB}},
                indent=2,
            )
            title = f"{fam} confluence ({cand.symbol} {cand.timeframe})"
            text = _HEADER.format(
                title=title,
                uuid=uuid.uuid4(),
                now=iso,
                kill_date=kill_date,
                score=cand.initial_score,
            ) + _BODY.format(
                symbol=cand.symbol,
                timeframe=cand.timeframe,
                confirming_tfs=cand.confirming_tfs,
                entry_logic=cand.entry_logic,
                family=fam,
                evidence=cand.evidence,
                tuned_axis=cand.tuned_axis,
                variant=cand.variant,
                lane=cand.lane,
                provenance=provenance,
                kill_date=kill_date,
                vocab_json=vocab_json,
            )
            lint_brief(text, name=name)  # never emit a brief that fails its own lint
            if write_dir:
                pathlib.Path(write_dir).mkdir(parents=True, exist_ok=True)
                (pathlib.Path(write_dir) / name).write_text(text, encoding="utf-8")
            batch.append((name, iso))
            emitted.append((name, text))
        return emitted
