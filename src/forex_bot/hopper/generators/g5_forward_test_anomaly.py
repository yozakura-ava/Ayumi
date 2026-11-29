"""G5 — Forward-Test Anomaly Detector (Wave 1).

Reads per-strategy forward-test snapshots (baseline Sharpe, trailing-30d
Sharpe, per-session win rates, 30d drawdown, trade counts) and emits a brief
per anomaly type listed in the design (§4 G5):

- Sharpe decay > 50% vs baseline
- Per-session WR divergence (drop of >= 20 points, e.g. 60% -> 35%)
- Per-symbol drawdown > 6% in 30d
- Trade count < 25% of backtest rate for 5 consecutive sessions

Frequency when wired to cron: nightly (``bio-anomaly-nightly``).
"""

from __future__ import annotations

import datetime as _dt
import re
import uuid
from dataclasses import dataclass
from typing import Sequence

from forex_bot.hopper.brief_schema import lint_brief

SHARPE_DECAY_THRESHOLD = 0.50
SESSION_WR_DROP_POINTS = 20.0
DRAWDOWN_LIMIT = 6.0
TRADE_COUNT_RATIO = 0.25
TRADE_COUNT_SESSIONS = 5


@dataclass
class Anomaly:
    strategy: str
    kind: str
    detail: str


def detect_anomalies(snapshot: dict) -> list[Anomaly]:
    """snapshot keys (all optional per strategy):
    baseline_sharpe, trailing_sharpe, session_win_rates ({session: pct}),
    drawdown_30d_pct, recent_session_trade_counts (list), backtest_trade_rate.
    """
    out: list[Anomaly] = []
    name = str(snapshot.get("strategy", "unknown"))
    base = snapshot.get("baseline_sharpe")
    trail = snapshot.get("trailing_sharpe")
    if base is not None and trail is not None and base != 0:
        decay = (base - trail) / abs(base)
        if decay > SHARPE_DECAY_THRESHOLD:
            out.append(
                Anomaly(
                    name,
                    "sharpe_decay",
                    f"trailing 30d Sharpe {trail:.2f} vs baseline {base:.2f} "
                    f"({decay:.0%} decay > {SHARPE_DECAY_PCT:.0%} threshold)",
                )
            )
    wr = snapshot.get("session_win_rates") or {}
    for session, pct in wr.items():
        baseline_wr = (snapshot.get("session_baselines") or {}).get(session)
        if baseline_wr is not None and (baseline_wr - pct) >= SESSION_WR_DROP_POINTS:
            out.append(
                Anomaly(
                    name,
                    "session_wr_divergence",
                    f"{session} win rate {pct:.0f}% vs baseline {baseline_wr:.0f}% "
                    f"(drop >= {SESSION_WR_DROP_POINTS:.0f} pts)",
                )
            )
    dd = snapshot.get("drawdown_30d_pct")
    if dd is not None and dd > DRAWDOWN_LIMIT:
        out.append(Anomaly(name, "drawdown_breach", f"30d drawdown {dd:.1f}% > {DRAWDOWN_LIMIT:.0f}%"))
    counts = snapshot.get("recent_session_trade_counts") or []
    rate = snapshot.get("backtest_trade_rate")
    if rate and len(counts) >= TRADE_COUNT_SESSIONS:
        tail = counts[-TRADE_COUNT_SESSIONS:]
        if all(c < TRADE_COUNT_RATIO * rate for c in tail):
            out.append(
                Anomaly(
                    name,
                    "trade_count_starvation",
                    f"trade count < {TRADE_COUNT_RATIO:.0%} of backtest rate for "
                    f"{TRADE_COUNT_SESSIONS} consecutive sessions",
                )
            )
    return out


SHARPE_DECAY_PCT = SHARPE_DECAY_THRESHOLD * 100

_HEADER = """# Hopper Brief: {name}

**UUID:** {uuid}
**Source generator:** G5
**Generated at:** {now}
**Kill-date trigger:** trigger: date >= {kill_date}
**Initial score:** {score:.2f}
"""

_BODY = """
## HYPOTHESIS
Strategy **{strategy}** shows {kind}: {detail}. The leading hypothesis is a
regime-affinity mismatch — the static regime gate that produced the backtest
edge no longer matches live regime distribution. A variant with dynamic
affinity (rolling 60d regime distribution instead of a static tuple) should
restore expectancy or cleanly expose the edge as gone.

## MECHANISM
- Backtest edge was conditioned on a regime distribution observed in-sample.
- Live regime mix has shifted; the static affinity filter now selects bars where the edge is absent or inverted.
- Rolling 60d regime distribution re-weights exposure toward the currently active edge regime.
- Anomaly telemetry (Sharpe decay / WR divergence) confirms the conditioning variable, not the core signal, broke.

## TIMEFRAME ARBITRAGE
Regime state moves on H1+ horizons while the strategy trades intraday;
re-estimating affinity weekly on rolling data gives the variant a slower,
more stable conditioning layer than the fixed in-sample gate.

## EVIDENCE OUTSIDE BACKTEST
- Regime-switching degradation of conditioned strategies is a standard failure mode in FX/equity strategy literature; live-telemetry studies show decay concentrated in regime-transition windows.
- Internal forward-test health snapshots (data/forward_test_health.json) and regime validation reports (docs/factory/) provide the corroboration layer for this specific strategy.

## ALTERNATIVE EXPLANATIONS
- Cost regime change: spreads/commissions may have widened, deflating Sharpe without any signal decay.
- Execution drift: fill quality or slippage changes can mimic Sharpe decay in the trailing window.
- The baseline itself may be inflated by in-sample overfit (DSR borderline).

## KILL CRITERIA
- Rolling 60d Sharpe of the dynamic-affinity variant stays < 0.5 for 2 consecutive months.
- The anomaly persists with the variant live (same decay signature) after 30 trading sessions.
- Any FTMO daily-DD breach attributable to this strategy.

## RAW-MATERIAL PROVENANCE
- Anomaly: {detail}
- Snapshot strategy: {strategy}; design: docs/roadmaps/strategy-factory/rd-hopper-engine-design.md §4 G5.

## PROPOSED TUNING / VARIANT
- Replace regime_affinity=tuple('TRENDING',)-style static gates with a
  rolling 60d regime-distribution weight; keep all other parameters frozen.

## SUGGESTED OWNER LANE
research

## INITIAL CONTAINMENT
Does NOT touch production; quarantined in the hopper until score >= 0.65 OR
explicit human gate. Calibration mode (Wave 1) forbids auto-promotion.
"""


class ForwardTestAnomalyDetector:
    """G5 generator: detect anomalies in forward-test snapshots, emit briefs."""

    name = "G5"
    slug = "ft-anomaly"

    def emit_briefs(
        self,
        snapshots: Sequence[dict],
        *,
        now: _dt.datetime | None = None,
        known_keys: set[str] | None = None,
        write_dir: str | None = None,
    ) -> list[tuple[str, str]]:
        now = now or _dt.datetime.now(_dt.timezone.utc)
        known_keys = known_keys or set()
        out: list[tuple[str, str]] = []
        for snap in snapshots:
            for anomaly in detect_anomalies(snap):
                key = f"{anomaly.strategy}:{anomaly.kind}"
                if key in known_keys:
                    continue
                slug = re.sub(r"[^a-z0-9]+", "-", f"{anomaly.strategy}-{anomaly.kind}".lower()).strip("-")
                name = f"{self.slug}-{slug}.md"
                text = _HEADER.format(
                    name=f"Forward-test anomaly: {anomaly.strategy} ({anomaly.kind})",
                    uuid=uuid.uuid4(),
                    now=now.isoformat(timespec="seconds"),
                    kill_date=(now + _dt.timedelta(days=90)).date().isoformat(),
                    score=0.50,
                ) + _BODY.format(
                    strategy=anomaly.strategy,
                    kind=anomaly.kind,
                    detail=anomaly.detail,
                )
                lint_brief(text, name=name)  # never emit a brief that fails its own lint
                if write_dir:
                    import pathlib

                    pathlib.Path(write_dir).mkdir(parents=True, exist_ok=True)
                    (pathlib.Path(write_dir) / name).write_text(text, encoding="utf-8")
                out.append((name, text))
        return out
