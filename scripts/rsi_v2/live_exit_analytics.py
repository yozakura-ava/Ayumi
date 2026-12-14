"""live_exit_analytics.py — read-only exit analytics over the live trade ledger.

Card ce9c7be2 (PartB-3 of the record-everything Part B decomposition):
once the exit-event ledger (card eb8063b8, PR #34) records real close
rows, this module produces the per-slot / per-family exit analytics that
card e1ef1129's fresh RSI live-trade analysis consumes. READ-ONLY over
the ledger files — no live-path changes, no broker sessions, no writes
outside an optional ``--out`` report JSON (default: stdout only).

Honesty rules (inherited from exit_ledger.py / per_trade_emission.py):
  * a metric that cannot be computed from the rows is reported as
    ``None`` with a machine-readable reason — never a fabricated 0;
  * splits with fewer than ``min_split_n`` rows report ``INSUFFICIENT``
    (card e1ef1129 AC2) instead of a noisy percentage;
  * malformed ledger lines are counted and reported, never silently
    dropped;
  * every row carries raw broker identity (position ids are 6+ digits) —
    all emitted report surfaces mask such ids per HR55.

Splits covered (e1ef1129 AC2): family, cell_id (slot), session_at_entry,
and ``features.regime_label`` (PartB-2 capture) — each only where the
row count meets the threshold, otherwise ``INSUFFICIENT``. The sizing
fallback marker (``features.sizing_source == "fallback"``) is reported
per family/slot as ``sizing_fallback_n`` (card d157eaa7 markers).
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from rsi_v2.exit_ledger import active_ledger_rows

#: Versioned schema identity for the analytics report.
EXIT_ANALYTICS_SCHEMA = "ayumi-live-exit-analytics-v1"

#: Default live ledger root (first roster). Second rosters append their
#: own RSI_V2_LIVE_ARTIFACTS_DIR root via a repeatable --ledger flag.
DEFAULT_LEDGER = (
    "/home/ava-agent/services/ayumi-engine/data/rsi_v2/live/tft_trade_v1.jsonl"
)

#: Minimum rows for a split to be reported as a percentage (e1ef1129 AC2).
DEFAULT_MIN_SPLIT_N = 30

INSUFFICIENT = "INSUFFICIENT"

_FALLBACK_SIZING = "fallback"

#: HR55: any digit run of length >= 6 is treated as broker identity and
#: masked in emitted report surfaces.
_MASK_RE = re.compile(r"\d{6,}")


def mask_ids(value: Any) -> Any:
    """Mask 6+ digit runs in strings; recurse through dicts/lists (HR55).
    Dict KEYS are masked too — split surfaces key groups by raw row
    strings (family/slot/session), which carry broker/strategy identity."""
    if isinstance(value, str):
        return _MASK_RE.sub(lambda m: m.group(0)[:3] + "***", value)
    if isinstance(value, dict):
        return {mask_ids(k): mask_ids(v) for k, v in value.items()}
    if isinstance(value, list):
        return [mask_ids(v) for v in value]
    return value


# ---------------------------------------------------------------------------
# ledger reading
# ---------------------------------------------------------------------------
def read_ledger(paths: list[str]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Read jsonl ledger roots. Returns (rows, malformed) — malformed lines
    are kept as {path, line_no, reason}, never dropped silently."""
    rows: list[dict[str, Any]] = []
    malformed: list[dict[str, Any]] = []
    for path in paths:
        p = Path(path)
        if not p.exists():
            malformed.append({"path": mask_ids(path), "line_no": 0, "reason": "file absent"})
            continue
        with p.open() as fh:
            for line_no, line in enumerate(fh, 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError as exc:
                    malformed.append(
                        {
                            "path": mask_ids(str(p)),
                            "line_no": line_no,
                            "reason": f"json parse error: {exc.msg}",
                        }
                    )
    return rows, malformed


# ---------------------------------------------------------------------------
# pairing
# ---------------------------------------------------------------------------
def pair_trades(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Pair fill rows with close rows by position_id.

    Returns fills, closes, paired (list of dicts with both sides when a
    close matches a fill), and closes_unpaired_with_reason (close rows
    whose fill is absent from the ledger — e.g. pre-emission positions;
    reported honestly, not dropped).
    """
    fills: dict[str, dict[str, Any]] = {}
    closes: list[dict[str, Any]] = []
    skipped = Counter()
    for r in rows:
        event = r.get("event")
        pid = r.get("position_id")
        if event == "fill" and pid:
            fills[str(pid)] = r
        elif event == "close":
            closes.append(r)
        else:
            skipped[event if event else "<missing>"] += 1
    paired = []
    unpaired = []
    for c in closes:
        pid = c.get("position_id")
        f = fills.get(str(pid)) if pid is not None else None
        if f is None:
            unpaired.append(
                {
                    "position_id": str(pid),
                    "reason": "no fill row in the supplied ledger roots "
                    "(pre-emission position or second-account root not supplied)",
                }
            )
        else:
            paired.append({"fill": f, "close": c})
    return {
        "fills": list(fills.values()),
        "closes": closes,
        "paired": paired,
        "closes_unpaired": unpaired,
        "rows_skipped_by_event": dict(skipped),
    }


# ---------------------------------------------------------------------------
# per-group metrics
# ---------------------------------------------------------------------------
def _utc(ts: str):
    """Parse an ISO timestamp to UTC-aware; naive stamps are treated as UTC
    (ledger convention) rather than crashing on mixed naive/aware rows."""
    from datetime import datetime, timezone

    dt = datetime.fromisoformat(ts)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _r_values(pairs: list[dict[str, Any]]) -> list[float]:
    vals = []
    for p in pairs:
        r = p["close"].get("outcome_r")
        if isinstance(r, (int, float)):
            vals.append(float(r))
    return vals


def group_metrics(pairs: list[dict[str, Any]], min_n: int) -> dict[str, Any]:
    """Exit analytics for one group of paired trades. n < min_n on any
    percentage-bearing metric reports INSUFFICIENT instead (AC2)."""
    n_pairs = len(pairs)
    m: dict[str, Any] = {"n_pairs": n_pairs}
    rs = _r_values(pairs)
    m["n_with_outcome_r"] = len(rs)
    if rs:
        wins = sum(1 for r in rs if r > 0)
        m["win_rate"] = round(wins / len(rs), 4) if len(rs) >= min_n else INSUFFICIENT
        if len(rs) >= min_n:
            m["r_sum"] = round(sum(rs), 4)
            m["r_mean"] = round(statistics.fmean(rs), 4)
            m["r_distribution"] = {
                "min": round(min(rs), 4),
                "p50": round(statistics.median(rs), 4),
                "max": round(max(rs), 4),
            }
        else:
            m["r_distribution_reason"] = (
                f"only {len(rs)} close row(s) carry outcome_r, below the "
                f"n>={min_n} split threshold — distribution withheld"
            )
    else:
        m["win_rate"] = INSUFFICIENT
        m["outcome_r_reason"] = (
            "outcome_r is None on every close row (live path pre-deploy or "
            "wire lacking closePositionDetail)"
        )
    m["exit_reasons"] = dict(
        Counter(
            "unattributed(null)"
            if p["close"].get("exit_reason") is None
            else str(p["close"].get("exit_reason"))
            for p in pairs
        )
    )
    mfe_ok = sum(1 for p in pairs if isinstance(p["close"].get("mfe_r"), (int, float)))
    mae_ok = sum(1 for p in pairs if isinstance(p["close"].get("mae_r"), (int, float)))
    m["mfe_coverage"] = {"n": mfe_ok}
    m["mae_coverage"] = {"n": mae_ok}
    if mfe_ok < n_pairs:
        m["mfe_coverage"]["reason"] = "mfe_r None on remaining rows"
    if mae_ok < n_pairs:
        m["mae_coverage"]["reason"] = "mae_r None on remaining rows"
    holds = []
    for p in pairs:
        ets, xts = p["fill"].get("entry_ts"), p["close"].get("exit_ts")
        try:
            t_in = _utc(str(ets))
            t_out = _utc(str(xts))
            holds.append((t_out - t_in).total_seconds() / 3600.0)
        except (ValueError, TypeError):
            pass
    m["holding_hours"] = (
        {"n": len(holds), "p50": round(statistics.median(holds), 2)}
        if holds
        else {"n": 0, "reason": "entry_ts/exit_ts not both present"}
    )
    fb = sum(
        1
        for p in pairs
        if (p["fill"].get("features") or {}).get("sizing_source") == _FALLBACK_SIZING
    )
    m["sizing_fallback_n"] = fb
    return m


def split_metrics(
    pairs: list[dict[str, Any]], key_fn, min_n: int
) -> dict[str, dict[str, Any]]:
    """Group pairs by key_fn(fill, close) and report group_metrics per
    group; groups below min_n collapse to an INSUFFICIENT stub (AC2)."""
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for p in pairs:
        key = key_fn(p["fill"], p["close"])
        if key is None:
            continue
        groups[str(key)].append(p)
    out: dict[str, dict[str, Any]] = {}
    for key, ps in groups.items():
        if len(ps) < min_n:
            out[key] = {INSUFFICIENT: True, "n_pairs": len(ps)}
        else:
            out[key] = group_metrics(ps, min_n)
    return out


def _feat(fill: dict[str, Any], name: str) -> Any:
    return (fill.get("features") or {}).get(name)


def build_analytics(
    rows: list[dict[str, Any]],
    malformed: list[dict[str, Any]],
    min_n: int = DEFAULT_MIN_SPLIT_N,
    ledger_paths: list[str] | None = None,
) -> dict[str, Any]:
    """Full analytics report over ledger rows (read-only; HR55-masked)."""
    rows = list(active_ledger_rows(rows))
    p = pair_trades(rows)
    report: dict[str, Any] = {
        "schema": EXIT_ANALYTICS_SCHEMA,
        "ledger_paths": [mask_ids(x) for x in (ledger_paths or [])],
        "ledger_rows_read": len(rows),
        "malformed_lines": malformed,
        "pairing": {
            "n_fills": len(p["fills"]),
            "n_closes": len(p["closes"]),
            "n_paired": len(p["paired"]),
            "closes_unpaired": p["closes_unpaired"],
            "rows_skipped_by_event": p["rows_skipped_by_event"],
        },
        "overall": group_metrics(p["paired"], min_n),
        "splits": {
            "by_family": split_metrics(
                p["paired"], lambda f, c: f.get("family"), min_n
            ),
            "by_slot": split_metrics(
                p["paired"], lambda f, c: f.get("cell_id"), min_n
            ),
            "by_session": split_metrics(
                p["paired"], lambda f, c: f.get("session_at_entry"), min_n
            ),
            "by_regime_label": split_metrics(
                p["paired"], lambda f, c: _feat(f, "regime_label"), min_n
            ),
        },
    }
    return mask_ids(report)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Read-only exit analytics over live trade ledgers (card ce9c7be2)."
    )
    ap.add_argument(
        "--ledger",
        action="append",
        default=None,
        help="ledger jsonl path (repeatable; default: first-roster live root)",
    )
    ap.add_argument(
        "--min-split-n",
        type=int,
        default=DEFAULT_MIN_SPLIT_N,
        help="minimum rows for a split percentage (default 30; below -> INSUFFICIENT)",
    )
    ap.add_argument("--out", help="optional report JSON path (default stdout)")
    args = ap.parse_args(argv)
    ledger_paths = args.ledger if args.ledger else [DEFAULT_LEDGER]
    rows, malformed = read_ledger(ledger_paths)
    report = build_analytics(rows, malformed, args.min_split_n, ledger_paths)
    payload = json.dumps(report, indent=2, default=str)
    if args.out:
        Path(args.out).write_text(payload)
        print(f"report written: {args.out}")
    else:
        print(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
