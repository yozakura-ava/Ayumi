"""clean_boundary.py — shared sustained-clean boundary predicate (B6-1 m2).

ONE named, importable, test-pinned module (council round-3 amendment 2,
card 217e0657): the single source of truth for the sustained-clean feed
criterion. The runner's v2-anchor-set gate consumes it (``anchor_set.py``);
card 5bc7e9dd's engine-side feed_ok signal aligns to these constants where
importable; the workspace watcher's criterion (watcher 505b3122
sustained-recovery) is documented against this module — constants +
criterion recorded on the debt card; vendoring follow-up only if drift
materializes.

Criterion (council round-2 amendment 1, superseding the ≥2-closes-only
form): sustained per-symbol M5 freshness ≤330s held ≥30 MINUTES, with ≥2
consecutive ON-SCHEDULE M5 closes per symbol as the burst-defeating floor.
"On-schedule" = the bar's close timestamp within ≤30s of the 5-minute
boundary — a MECHANICAL timestamp test, never a record-time judgment.

Why sustained: the 2026-11-24 partial bursts at 22:40:20Z + ~23:20Z
produced momentarily-fresh bars ~40min apart that would pass any
instantaneous ≤330s check, baking partially-gapped bars into the highest-
consequence artifact (the v2 OOS anchor set). A single-instant check is
INSUFFICIENT by construction (council hardening amendment 4a).

Mechanical evidence contract (the predicate consumes timestamps only):

    {"symbols": {"<SYMBOL>": {"readings": [
        {"observed_at_utc": "...", "bar_close_utc": "...",
         "freshness_seconds": <optional>}...]}}}

Per symbol, the readings must prove:
* freshness — ``observed_at − bar_close ≤ MAX_FRESHNESS_SECONDS`` for
  EVERY reading (a supplied ``freshness_seconds`` must agree with the
  derived gap within FRESHNESS_DERIVED_TOLERANCE_SECONDS, else the
  evidence is internally inconsistent → refuse; fail-loud over silent
  reconciliation);
* sustain — reading span (last observed_at − first observed_at)
  ≥ SUSTAIN_MINUTES;
* burst-defeat — ≥ REQUIRED_ON_SCHEDULE_CLOSES readings whose
  ``bar_close_utc`` sits within ON_SCHEDULE_TOLERANCE_SECONDS of a
  5-minute boundary, at CONSECUTIVE boundary slots (slot(n+1) == slot(n)+1
  — two closes on the SAME boundary slot count once).

Determinism / purity: stdlib only, no I/O, no wall clock — identical
evidence → identical verdict. Fail-loud: malformed evidence raises
``BoundaryError``; a criterion breach returns ``status="refused"`` with
named reasons (both are loud; neither invents a pass).
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

#: per-symbol M5 freshness ceiling (watcher convention cited on card
#: 217e0657 AC4: M5 freshness ≤330s; the cited scripts/ops watcher module
#: does not exist at that path — this module is the single source now,
#: per council round-3 amendment 2).
MAX_FRESHNESS_SECONDS = 330
#: sustained-clean duration floor (round-2 amendment 1: ≥30 minutes).
SUSTAIN_MINUTES = 30
#: on-schedule tolerance around the 5-minute boundary (round-2 amendment 1).
ON_SCHEDULE_TOLERANCE_SECONDS = 30
#: burst-defeating floor of consecutive on-schedule closes per symbol.
REQUIRED_ON_SCHEDULE_CLOSES = 2
#: M5 boundary period.
M5_BOUNDARY_SECONDS = 300
#: allowed drift between a supplied freshness_seconds and the timestamp-
#: derived gap (evidence internal-consistency tolerance).
FRESHNESS_DERIVED_TOLERANCE_SECONDS = 2


class BoundaryError(RuntimeError):
    """Malformed sustained-clean evidence (fail-loud; never a silent pass)."""


def _parse_utc(value: Any, field: str) -> datetime:
    if not isinstance(value, str) or not value:
        raise BoundaryError(f"{field} must be a non-empty ISO UTC string, "
                            f"got {value!r}")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise BoundaryError(f"{field} is not ISO-parseable: {value!r} "
                            f"({exc})") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _derived_freshness(observed: datetime, bar_close: datetime) -> float:
    return (observed - bar_close).total_seconds()


def _boundary_slot(ts: datetime) -> int:
    epoch = ts.timestamp()
    return int(epoch // M5_BOUNDARY_SECONDS)


def _on_schedule(bar_close: datetime) -> bool:
    offset = abs((bar_close.timestamp() % M5_BOUNDARY_SECONDS))
    offset = min(offset, M5_BOUNDARY_SECONDS - offset)
    return offset <= ON_SCHEDULE_TOLERANCE_SECONDS


def evaluate_symbol(symbol: str, readings: Any) -> dict[str, Any]:
    """Evaluate ONE symbol's readings against the sustained-clean criterion.
    Returns the per-symbol verdict row (status ok / refused + reasons)."""
    reasons: list[str] = []
    if not isinstance(readings, dict) or not isinstance(
            readings.get("readings"), list) or not readings["readings"]:
        raise BoundaryError(
            f"symbol {symbol!r} evidence must carry a non-empty 'readings' "
            f"list, got {readings!r}")
    parsed = []
    for i, r in enumerate(readings["readings"]):
        if not isinstance(r, dict):
            raise BoundaryError(f"symbol {symbol!r} reading {i} is not an "
                                "object")
        observed = _parse_utc(r.get("observed_at_utc"),
                              f"symbol {symbol!r} reading {i} observed_at_utc")
        bar_close = _parse_utc(r.get("bar_close_utc"),
                               f"symbol {symbol!r} reading {i} bar_close_utc")
        if bar_close > observed:
            raise BoundaryError(
                f"symbol {symbol!r} reading {i}: bar_close_utc is after "
                "observed_at_utc — evidence is not chronological")
        supplied = r.get("freshness_seconds")
        derived = _derived_freshness(observed, bar_close)
        if supplied is not None:
            try:
                supplied_val = float(supplied)
            except (TypeError, ValueError) as exc:
                raise BoundaryError(
                    f"symbol {symbol!r} reading {i}: freshness_seconds is "
                    f"not a number: {supplied!r}") from exc
            if abs(supplied_val - derived) > FRESHNESS_DERIVED_TOLERANCE_SECONDS:
                raise BoundaryError(
                    f"symbol {symbol!r} reading {i}: supplied "
                    f"freshness_seconds={supplied_val} contradicts the "
                    f"timestamp-derived gap {derived:.0f}s (±"
                    f"{FRESHNESS_DERIVED_TOLERANCE_SECONDS}s) — refusing "
                    "inconsistent evidence")
        parsed.append({"observed": observed, "bar_close": bar_close,
                       "freshness": derived})

    ordered = parsed
    for a, b in zip(ordered, ordered[1:], strict=False):
        if b["observed"] < a["observed"]:
            raise BoundaryError(
                f"symbol {symbol!r}: readings are not in chronological "
                "observed_at_utc order — refusing to sort silently")

    fresh_breaches = [i for i, p in enumerate(ordered)
                      if p["freshness"] > MAX_FRESHNESS_SECONDS]
    if fresh_breaches:
        reasons.append(
            f"freshness breached the {MAX_FRESHNESS_SECONDS}s ceiling at "
            f"readings {fresh_breaches}")

    span_seconds = ((ordered[-1]["observed"] - ordered[0]["observed"])
                    .total_seconds())
    if span_seconds < SUSTAIN_MINUTES * 60:
        reasons.append(
            f"clean span {span_seconds / 60:.1f}min < required "
            f"{SUSTAIN_MINUTES}min")

    on_schedule = [p for p in ordered if _on_schedule(p["bar_close"])]
    slots = sorted({_boundary_slot(p["bar_close"]) for p in on_schedule})
    consecutive = 1 if slots else 0
    run = 1 if slots else 0
    for a, b in zip(slots, slots[1:], strict=False):
        run = run + 1 if b == a + 1 else 1
        consecutive = max(consecutive, run)
    if consecutive < REQUIRED_ON_SCHEDULE_CLOSES:
        reasons.append(
            f"only {consecutive} consecutive on-schedule M5 close(s) "
            f"(±{ON_SCHEDULE_TOLERANCE_SECONDS}s of the "
            f"{M5_BOUNDARY_SECONDS}s boundary) — the burst-defeating floor "
            f"requires {REQUIRED_ON_SCHEDULE_CLOSES}")

    return {
        "symbol": symbol,
        "status": "ok" if not reasons else "refused",
        "reasons": reasons,
        "readings": len(ordered),
        "clean_span_minutes": round(span_seconds / 60, 3),
        "on_schedule_closes": len(on_schedule),
        "max_consecutive_on_schedule": consecutive,
        "max_freshness_seconds": round(max(p["freshness"]
                                           for p in ordered), 3),
    }


def evaluate_sustained_clean(evidence: Any) -> dict[str, Any]:
    """Evaluate the whole evidence payload against the sustained-clean
    criterion (EVERY symbol must pass). Malformed evidence raises
    BoundaryError; a criterion breach is a ``refused`` verdict with named
    reasons. Pure + deterministic."""
    if not isinstance(evidence, dict) or not isinstance(
            evidence.get("symbols"), dict) or not evidence["symbols"]:
        raise BoundaryError(
            "evidence must be {'symbols': {<SYMBOL>: {'readings': [...]}}} "
            "with at least one symbol")
    per_symbol = [evaluate_symbol(sym, readings)
                  for sym, readings in sorted(evidence["symbols"].items())]
    refused = [row for row in per_symbol if row["status"] != "ok"]
    return {
        "status": "ok" if not refused else "refused",
        "criterion": {
            "max_freshness_seconds": MAX_FRESHNESS_SECONDS,
            "sustain_minutes": SUSTAIN_MINUTES,
            "on_schedule_tolerance_seconds": ON_SCHEDULE_TOLERANCE_SECONDS,
            "required_on_schedule_closes": REQUIRED_ON_SCHEDULE_CLOSES,
            "m5_boundary_seconds": M5_BOUNDARY_SECONDS,
        },
        "symbols": per_symbol,
        "refused_symbols": [row["symbol"] for row in refused],
    }
