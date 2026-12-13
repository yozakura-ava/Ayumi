#!/usr/bin/env python3
"""Position-SL watchdog — D3 of card 51f6e373 (Owner's 30-minute rule).

"Safeguards must check for unprotected open positions AT LEAST ONCE EVERY 30
MINUTES WHEN WE HAVE OPEN POSITIONS."

Cadence contract: one sweep per invocation by default (the systemd-timer
shape; run it on a <=30-min timer). ``--loop`` sweeps every
``--interval-min`` (default 30, REFUSED above 30 — the requirement is a
ceiling, not a target). Zero open positions → idle no-op (exit 0, no alert
rows) — the watchdog costs nothing while flat.

Per sweep (read-only watcher — remediation stays in the separate, gated
``remediate_position_sl.py``):
  1. open positions via broker IPC (SINGLE-SESSION RULE; fail-closed —
     broker down is a LOUD alert + nonzero exit, never silence);
  2. per-position server-verified SL (a position without one is a HIGH
     alert row + nonzero exit);
  3. per-position floating loss vs the ledger intent's intended stop
     distance — >=3x past (price-space, the incident signature) is a
     CRITICAL alert with a close-at-market RECOMMENDATION (never executed
     here);
  4. aggregate unrealized PnL vs ``--daily-cap-ccy`` (named UNAVAILABLE
     when no cap is configured — never fabricated).

Alerts: append-only JSONL rows to
``data/ops/position_sl_watchdog_alerts.jsonl`` (ops-alert contract of
``scripts/update_market_bars.py``, card 88295aa0 lineage: ts / source /
severity / category, keyed on positive evidence) + ``logger.critical``.

NO duckdb (writer-lock). Tests use fakes — never the live socket.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT / "src" / "forex_bot") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src" / "forex_bot"))
if str(REPO_ROOT / "scripts" / "ops") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "scripts" / "ops"))

from ctrader_broker.client import BrokerClient  # noqa: E402
from ctrader_broker.errors import (  # noqa: E402
    BrokerProtocolError,
    BrokerUnavailableError,
)
from verify_position_sl import (  # noqa: E402
    _as_float,
    _as_pid,
    load_ledger_intents,
)

logger = logging.getLogger("ayumi.ops.position_sl_watchdog")

#: Canonical ops-alert stream (D3's file; D4's engine alerts land here too,
#: distinguished by the ``source`` field).
DEFAULT_ALERTS = REPO_ROOT / "data" / "ops" / "position_sl_watchdog_alerts.jsonl"
#: Live intent ledger (card a10f24b3: absolute-anchor rule — the old
#: REPO_ROOT/runs/tft-real-20261124 default was the DEAD prior forward-test
#: file; the live run's emission lands at the services root). An IMPLICIT
#: default that is absent/unreadable refuses fail-closed (exit 5 + HIGH
#: alert) — never a silent empty-intent sweep.
DEFAULT_LEDGER = Path(
    "/home/ava-agent/services/ayumi-engine/data/rsi_v2/live/tft_trade_v1.jsonl"
)

#: Owner's ceiling: the watchdog must run at least this often while open
#: positions exist. An interval above this REFUSES at startup (exit 2).
MAX_INTERVAL_MIN = 30.0


def write_alert(path: Path, entry: dict) -> Path:
    """Append one ops-alert JSONL row (positive-evidence contract)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "source": "position_sl_watchdog",
        **entry,
    }
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(payload) + "\n")
    logger.critical(
        "WATCHDOG ALERT: %s %s (alert -> %s)",
        entry.get("severity"), entry.get("category"), path,
    )
    return path


#: Floating-loss escalation multiples over the ledger's intended max loss
#: (currency) — HIGH alert at 1x, CRITICAL + close-at-market RECOMMENDATION
#: (never executed here) at 3x, the incident's signature.
BREACH_MULTIPLE = 1.0
CRITICAL_MULTIPLE = 3.0

#: Ledger intent keys that may carry a CURRENCY max-loss. Without one the
#: per-position floating-loss check is named UNAVAILABLE (contract sizes
#: are not derivable from server rows — never fabricated).
_LEDGER_RISK_KEYS = ("risk_amount", "max_loss", "intended_max_loss", "risk_ccy")


def _first_key(row: dict, keys: tuple[str, ...]) -> Any:
    for key in keys:
        if key in row and row[key] is not None:
            return row[key]
    return None


def sweep(
    client: BrokerClient,
    *,
    alerts_path: Path,
    ledger_path: Path,
    daily_cap_ccy: float | None,
    out: Any = sys.stdout,
    ledger_strict: bool = False,
) -> int:
    """One watchdog sweep; returns the process exit code for the sweep.

    ``ledger_strict`` (card a10f24b3): True when the caller used the
    IMPLICIT default ledger — a missing/unreadable default is then a
    loud HIGH alert + exit 5, never a silent empty-intent sweep. An
    explicitly passed ``--ledger`` keeps the named best-effort degrade.
    """
    try:
        snap = client.positions()
    except BrokerUnavailableError as exc:
        write_alert(
            alerts_path,
            {
                "severity": "HIGH",
                "category": "position_sl_watchdog_broker_down",
                "error": str(exc),
                "note": "open-position SL state UNKNOWN — fail-closed loud",
            },
        )
        print(f"BROKER DOWN: {exc}", file=sys.stderr)
        return 3
    except BrokerProtocolError as exc:
        write_alert(
            alerts_path,
            {
                "severity": "HIGH",
                "category": "position_sl_watchdog_protocol_error",
                "error_code": exc.error_code,
                "error": str(exc),
            },
        )
        print(f"BROKER PROTOCOL ERROR ({exc.error_code}): {exc}", file=sys.stderr)
        return 4

    rows = [r for r in (snap.get("positions") or []) if isinstance(r, dict)]
    if not rows:
        print(
            "WATCHDOG: zero open positions — idle no-op "
            f"(as_of={snap.get('as_of')})",
            file=out,
        )
        return 0

    try:
        intents = load_ledger_intents(ledger_path)
    except FileNotFoundError as exc:
        if ledger_strict:
            write_alert(
                alerts_path,
                {
                    "severity": "HIGH",
                    "category": "position_sl_watchdog_ledger_unavailable",
                    "error": str(exc),
                    "note": "default intent ledger absent/unreadable — "
                    "intent reconciliation refused fail-closed (card "
                    "a10f24b3); pass --ledger explicitly to override",
                },
            )
            print(
                f"LEDGER REFUSED (E_LEDGER_UNAVAILABLE): default intent "
                f"ledger absent/unreadable ({exc}) — sweep refuses a "
                "silent no-op; see alert row",
                file=sys.stderr,
            )
            return 5
        intents = {}

    alerts: list[dict] = []
    naked = 0
    total_pnl = 0.0
    pnl_known = True
    floating_checked = 0
    floating_unavailable = 0
    for row in rows:
        pid = _as_pid(row.get("position_id"))
        symbol = row.get("symbol")
        side = str(row.get("side") or "").strip().lower()
        sl_server = _as_float(row.get("sl"))
        pnl = _as_float(row.get("unrealized_pnl"))
        entry = _as_float(row.get("entry_price"))
        intent = intents.get(pid) if pid is not None else None
        intended_sl = (intent or {}).get("sl_intended")
        if sl_server is None or sl_server <= 0:
            naked += 1
            alerts.append(
                {
                    "severity": "HIGH",
                    "category": "position_sl_missing",
                    "position_id": pid,
                    "symbol": symbol,
                    "side": side,
                    "entry_price": entry,
                    "intended_sl": intended_sl,
                    "sl_server": sl_server,
                    "note": "open position WITHOUT server-side SL "
                    "(remediation: scripts/ops/remediate_position_sl.py)",
                }
            )
        if pnl is None:
            pnl_known = False
        else:
            total_pnl += pnl
        # Floating loss vs intended max (currency, from the ledger intent
        # when it carries an explicit risk amount): 1x = HIGH breach,
        # 3x = CRITICAL + close-at-market RECOMMENDATION (never executed).
        intended_max = _as_float(_first_key(intent or {}, _LEDGER_RISK_KEYS)) \
            if intent else None
        if pnl is not None and intended_max is not None and intended_max > 0:
            floating_checked += 1
            if pnl <= -CRITICAL_MULTIPLE * intended_max:
                alerts.append(
                    {
                        "severity": "CRITICAL",
                        "category": "floating_loss_3x_intended_max",
                        "position_id": pid,
                        "symbol": symbol,
                        "unrealized_pnl": pnl,
                        "intended_max_loss": intended_max,
                        "recommendation": "close-at-market (RECOMMENDATION only "
                        "— this watcher never closes)",
                    }
                )
            elif pnl <= -BREACH_MULTIPLE * intended_max:
                alerts.append(
                    {
                        "severity": "HIGH",
                        "category": "floating_loss_past_intended_max",
                        "position_id": pid,
                        "symbol": symbol,
                        "unrealized_pnl": pnl,
                        "intended_max_loss": intended_max,
                    }
                )
        else:
            floating_unavailable += 1
        if intent is not None and (intent.get("sl_intended") is not None) \
                and sl_server is not None and sl_server > 0 \
                and abs(sl_server - intent["sl_intended"]) > 1e-9:
            alerts.append(
                {
                    "severity": "INFO",
                    "category": "position_sl_differs_from_intent",
                    "position_id": pid,
                    "symbol": symbol,
                    "sl_server": sl_server,
                    "sl_intended": intent.get("sl_intended"),
                    "note": "server SL present but differs from ledger intent "
                    "(reported, not a breach)",
                }
            )

    cap_line = "UNAVAILABLE (no --daily-cap-ccy configured — not fabricated)"
    cap_breached = False
    if daily_cap_ccy is not None:
        if pnl_known:
            cap_line = f"aggregate_pnl={total_pnl:.2f} daily_cap=-{daily_cap_ccy:.2f}"
            cap_breached = total_pnl <= -abs(daily_cap_ccy)
            if cap_breached:
                alerts.append(
                    {
                        "severity": "CRITICAL",
                        "category": "daily_cap_breach",
                        "aggregate_unrealized_pnl": total_pnl,
                        "daily_cap_ccy": daily_cap_ccy,
                    }
                )
        else:
            cap_line = (
                "UNAVAILABLE (server rows missing unrealized_pnl — "
                "aggregate check not fabricated)"
            )

    for entry in alerts:
        write_alert(alerts_path, entry)

    floating_line = (
        f"floating_vs_intent checked={floating_checked} "
        f"unavailable={floating_unavailable}"
        + (" (no currency risk in ledger intents — not fabricated)"
           if floating_unavailable and floating_checked == 0 else "")
    )
    summary = (
        f"WATCHDOG: positions={len(rows)} naked={naked} alerts={len(alerts)} "
        f"aggregate_pnl_check={cap_line} floating_check={floating_line} "
        f"ledger={'loaded' if intents else 'UNAVAILABLE (intent ledger not found)'} "
        f"as_of={snap.get('as_of')}"
    )
    print(summary, file=out)
    # Exit 1 on ANY breach-tier alert (HIGH/CRITICAL): naked SL, daily-cap
    # breach, floating-loss past intended max. INFO rows (e.g. SL differs
    # from intent) are reported, not a breach — they do not flip the exit.
    breach_tier = any(a.get("severity") in ("HIGH", "CRITICAL") for a in alerts)
    return 1 if breach_tier else 0


def run(argv: list[str] | None = None, *, out: Any = sys.stdout) -> int:
    parser = argparse.ArgumentParser(
        description="Position-SL watchdog (card 51f6e373 D3) — read-only; "
        "sweep cadence ceiling 30 min."
    )
    parser.add_argument("--alerts", type=Path, default=DEFAULT_ALERTS)
    parser.add_argument("--ledger", type=Path, default=None,
                        help="intent ledger jsonl (default: live services-root "
                        "ledger — STRICT: an absent default alerts + exits 5; "
                        "an explicit path keeps best-effort degrade)")
    parser.add_argument("--socket", default=None)
    parser.add_argument("--timeout-s", type=float, default=30.0)
    parser.add_argument("--daily-cap-ccy", type=float, default=None,
                        help="aggregate unrealized-PnL floor (positive number)")
    parser.add_argument("--interval-min", type=float, default=MAX_INTERVAL_MIN,
                        help="sweep cadence in minutes (ceiling 30)")
    parser.add_argument("--loop", action="store_true",
                        help="sweep forever every --interval-min "
                        "(default: ONE sweep, timer-driven shape)")
    args = parser.parse_args(argv)

    if not (0 < args.interval_min <= MAX_INTERVAL_MIN):
        print(
            f"CONFIG ERROR: --interval-min must be in (0, {MAX_INTERVAL_MIN}] — "
            "the 30-minute requirement is a CEILING "
            f"(got {args.interval_min}); refusing to run slower than the rule.",
            file=sys.stderr,
        )
        return 2
    if args.daily_cap_ccy is not None and args.daily_cap_ccy <= 0:
        print("CONFIG ERROR: --daily-cap-ccy must be a positive number.",
              file=sys.stderr)
        return 2

    client = BrokerClient(args.socket, timeout_s=args.timeout_s)
    ledger_strict = args.ledger is None
    if args.ledger is None:
        args.ledger = DEFAULT_LEDGER
    while True:
        code = sweep(
            client,
            alerts_path=args.alerts,
            ledger_path=args.ledger,
            daily_cap_ccy=args.daily_cap_ccy,
            out=out,
            ledger_strict=ledger_strict,
        )
        if not args.loop:
            return code
        time.sleep(args.interval_min * 60.0)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    return run()


if __name__ == "__main__":
    sys.exit(main())
