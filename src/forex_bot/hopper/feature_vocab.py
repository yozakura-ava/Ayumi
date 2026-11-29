"""G3-lite feature vocabulary — the confluence→confidence bridge (card 64695902).

Memo §4 G-batch 3 (``docs/audits/ayumi-hopper-design-review-2026-11.md``):
confluence-mining briefs carry a machine-readable ``feature_vocab`` block
whose keys follow the confidence engine's existing vocabulary, joinable to
``ConfidenceLearner.feature_names``. The pin is mirrored from
``src/forex_bot/confidence/confluence.py``'s ``ConfluenceResult`` and kept
honest by a source-text citation test — nothing in this module (or under
``forex_bot.hopper``) imports ``forex_bot.confidence`` at runtime
(AC4: zero production wiring).

Family dedupe (dc-rsi/kz-adx/sq-vol) replaces the not-yet-existing Pearson
orthogonality matrix (roadmap K6): within a dedupe window at most one brief
per family may exist — same-family candidates are correlated by
construction, which is exactly what the deferred Pearson < 0.7 gate would
have measured.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

#: Machine-readable block key carried in a brief's fenced JSON.
FEATURE_VOCAB_KEY = "feature_vocab"

#: Pinned feature vocabulary (memo §4 G-batch 3 AC2). Order is canonical:
#: it is the order of the emitted feature vector / feature-names join.
PINNED_VOCAB: tuple[str, ...] = (
    "agreeing_strategies_count",
    "agreeing_types",
    "cross_type_agreement",
    "confluence_score",
)

#: Pinned mirror of ``ConfluenceResult`` (confluence.py): live dataclass
#: field → learner slug derived from it (``None`` = informational field with
#: no learner slug; memo §4 pins exactly four slugs). The source-text test in
#: ``tests/hopper/test_feature_vocab.py`` parses the live dataclass and
#: asserts this mapping still matches — drift on either side fails the pin
#: and forces a conscious re-mirror (AC2), with no runtime import (AC4).
PINNED_CONFLUENCE_FIELDS: tuple[tuple[str, str | None], ...] = (
    ("agreeing_strategies", "agreeing_strategies_count"),  # len(agreeing_strategies)
    ("agreeing_types", "agreeing_types"),  # len(agreeing_types)
    ("agreeing_timeframes", None),  # informational; memo §4 pins no slug
    ("cross_type_agreement", "cross_type_agreement"),  # bool → 0.0/1.0
    ("confluence_score", "confluence_score"),  # float, clamped to [0, 1]
)

#: Confluence-mining families (memo §4). Same-family briefs are treated as
#: correlated — dedupe replaces the deferred Pearson matrix (roadmap K6).
FAMILIES: tuple[str, ...] = ("dc-rsi", "kz-adx", "sq-vol")

_FENCE_RE = re.compile(r"```(?:json)?\s*\n(.*?)```", re.DOTALL)

_MIN_TS = datetime.min.replace(tzinfo=timezone.utc)


class FeatureVocabError(ValueError):
    """Raised when a brief's feature_vocab block is missing or invalid."""

    def __init__(self, errors: list[str]) -> None:
        self.errors = errors
        super().__init__("feature_vocab invalid: " + "; ".join(errors))


def extract_feature_vocab(text: str) -> dict[str, Any]:
    """Extract the ``feature_vocab`` mapping from a brief's fenced JSON block.

    Uses the same fenced-JSON channel the Edge adapter uses for score stubs;
    the two cannot capture each other's block because a stub block never
    carries ``feature_vocab`` and a vocab block never carries a stub key.

    Fail-loud (machine-readable vocab is *required* on confluence-mining
    briefs): raises :class:`FeatureVocabError` when no fence carries the key,
    the value is not a JSON object, or the fence is unparsable JSON. When
    several vocab blocks exist, the first wins.
    """
    errors: list[str] = []
    for match in _FENCE_RE.finditer(text):
        try:
            block = json.loads(match.group(1))
        except json.JSONDecodeError:
            continue
        if not isinstance(block, dict) or FEATURE_VOCAB_KEY not in block:
            continue
        vocab = block[FEATURE_VOCAB_KEY]
        if isinstance(vocab, dict):
            return vocab
        errors.append(
            f"{FEATURE_VOCAB_KEY} must be a JSON object, got {type(vocab).__name__}"
        )
    if errors:
        raise FeatureVocabError(errors)
    raise FeatureVocabError([f"no fenced JSON block carries '{FEATURE_VOCAB_KEY}'"])


def validate_feature_vocab(vocab: dict[str, Any]) -> None:
    """Validate *vocab* against the pinned vocabulary (AC2).

    Contract (machine-readable means typed — no stringly-typed values):

    - every key must be in ``PINNED_VOCAB``; unknown slugs are rejected
      (the join to ``ConfidenceLearner.feature_names`` would otherwise be
      silently wrong);
    - every pinned slug must be present;
    - ``agreeing_strategies_count`` / ``agreeing_types``: non-negative ints
      (bool excluded);
    - ``cross_type_agreement``: bool;
    - ``confluence_score``: number in [0, 1] (``ConfluenceDetector`` clamps
      its score to 1.0).

    Raises :class:`FeatureVocabError` listing every violation at once.
    """
    errors: list[str] = []
    unknown = sorted(key for key in vocab if key not in PINNED_VOCAB)
    if unknown:
        errors.append(f"unknown slugs (not in pinned vocabulary): {unknown}")
    missing = [slug for slug in PINNED_VOCAB if slug not in vocab]
    if missing:
        errors.append(f"missing pinned slugs: {missing}")
    for key in ("agreeing_strategies_count", "agreeing_types"):
        if key in vocab:
            value = vocab[key]
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                errors.append(f"{key} must be a non-negative int, got {value!r}")
    if "cross_type_agreement" in vocab and not isinstance(
        vocab["cross_type_agreement"], bool
    ):
        errors.append(
            f"cross_type_agreement must be a bool, got {vocab['cross_type_agreement']!r}"
        )
    if "confluence_score" in vocab:
        value = vocab["confluence_score"]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            errors.append(f"confluence_score must be a number, got {value!r}")
        elif not 0.0 <= float(value) <= 1.0:
            errors.append(f"confluence_score out of range [0,1]: {value!r}")
    if errors:
        raise FeatureVocabError(errors)


def feature_dict(vocab: dict[str, Any]) -> dict[str, float]:
    """Validated vocab → ordered ``{slug: float}`` feature dict (AC1 form).

    Re-validates defensively; raises :class:`FeatureVocabError` on any pin
    violation. Key order is ``PINNED_VOCAB`` order (canonical join order).
    """
    validate_feature_vocab(vocab)
    out: dict[str, float] = {}
    for slug in PINNED_VOCAB:
        value = vocab[slug]
        out[slug] = (
            (1.0 if value else 0.0) if isinstance(value, bool) else float(value)
        )
    return out


def feature_vector(vocab: dict[str, Any]) -> tuple[list[str], list[float]]:
    """Validated vocab → ``(feature_names, values)`` joinable to the learner.

    ``feature_names`` is ``PINNED_VOCAB`` order and ``values[i]`` corresponds
    to ``feature_names[i]`` — exactly the (names, vector) split
    ``ConfidenceLearner.train`` expects between its two arguments.
    """
    fd = feature_dict(vocab)
    return list(fd.keys()), list(fd.values())


def family_of(brief_name: str) -> str:
    """Family of a brief name/slug: ``dc-rsi-m15-dc20-hypothesis.md`` → ``dc-rsi``.

    Pinned families (:data:`FAMILIES`) match on the normalized prefix;
    anything else falls back to its first two dash/underscore tokens (generic
    families dedupe too). Normalization lowercases, strips a ``.md`` /
    ``-hypothesis`` suffix and maps underscores to dashes (wave-5 Edge
    briefs use underscores: ``killzone_adx_confluence`` → ``killzone-adx``;
    only the pinned three prefixes are family-canonical).
    """
    slug = re.sub(r"\.md$", "", brief_name.strip().lower())
    slug = re.sub(r"-hypothesis$", "", slug).replace("_", "-")
    for fam in FAMILIES:
        if slug == fam or slug.startswith(fam + "-"):
            return fam
    tokens = [tok for tok in slug.split("-") if tok]
    return "-".join(tokens[:2]) if tokens else slug


@dataclass(frozen=True)
class DedupeDecision:
    """One dedupe verdict for a brief (kept, or window-rejected)."""

    name: str
    family: str
    generated_at: datetime | None
    kept: bool
    reason: str  # "" when kept; "duplicate-family" when window-rejected


def parse_iso_ts(value: str) -> datetime | None:
    """Parse an ISO timestamp; naive values are assumed UTC. None if unparsable."""
    try:
        ts = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts


def dedupe_by_family(
    entries: Iterable[tuple[str, str]],
    *,
    window: timedelta,
) -> list[DedupeDecision]:
    """Family-level dedupe over ``(name, generated_at ISO)`` entries (AC3).

    Sorts oldest→newest (undated entries sort first) and keeps the first
    brief per family; a later same-family brief whose timestamp falls within
    *window* of that family's last KEPT brief is rejected with reason
    ``duplicate-family``. Once the window elapses the family may re-enter and
    the newly kept brief becomes the anchor. Undated entries never
    window-reject (they have no position on the timeline; the G3 generator
    always emits dated briefs).

    This is the deterministic stand-in for the deferred Pearson orthogonality
    matrix (roadmap K6): same-family candidates are correlated by
    construction, so at most one may exist per family per window.
    """
    parsed: list[tuple[datetime | None, str]] = [
        (parse_iso_ts(ts), name) for name, ts in entries
    ]
    parsed.sort(key=lambda item: (item[0] is not None, item[0] or _MIN_TS, item[1]))
    decisions: list[DedupeDecision] = []
    last_kept: dict[str, datetime] = {}
    for ts, name in parsed:
        fam = family_of(name)
        anchor = last_kept.get(fam)
        if anchor is not None and ts is not None and (ts - anchor) < window:
            decisions.append(
                DedupeDecision(
                    name=name,
                    family=fam,
                    generated_at=ts,
                    kept=False,
                    reason="duplicate-family",
                )
            )
            continue
        decisions.append(
            DedupeDecision(name=name, family=fam, generated_at=ts, kept=True, reason="")
        )
        if ts is not None:
            last_kept[fam] = ts
    return decisions
