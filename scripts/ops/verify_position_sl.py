#!/usr/bin/env python3
"""Server-truth SL verifier — D1 of card 51f6e373 (naked-SL incident class).

Incident (Owner 2026-11-25 00:52Z, outage beaea2e7): XAU short 306092629 ran
with NO server-side SL 00:49-01:00Z (price held above the intended SL ~4x the
intended max excursion) and survived until a TP fill closed it at 01:08:05Z —
TP luck, not SL protection. The emission ledger had recorded INTENDED sl_price
as if it were fact. This verifier ends the truth-lie: for every OPEN position
it reads the SERVER's SL/TP state through the broker's unix-socket IPC
(``ctrader_broker.client.BrokerClient`` — SINGLE-SESSION RULE: never a second
cTrader connection), reconciles against the intent ledger, appends append-only
``event=sl_verify`` rows, prints the naked/unprotected set, and exits nonzero
when any open position lacks a server-side SL.

NO duckdb anywhere (read-only duckdb is lock-blocked by the live market
writer — verified 2026-11-25T01:12Z). IPC + jsonl only.

Usage:
    PYTHONPATH=src/forex_bot .venv/bin/python3 scripts/ops/verify_position_sl.py
    scripts/ops/verify_position_sl.py --ledger PATH --events PATH --json

Exit codes:
    0  every open position carries a server-side SL (naked set empty)
    1  NAKED SET NONEMPTY (at least one open position without server SL)
    2  usage/config error
    3  broker unavailable (socket absent/refused/timeout — fail-closed)
    4  broker protocol error (error envelope / garbage reply)
    5  default intent ledger absent/unreadable — typed fail-closed refusal
       (card a10f24b3); an EXPLICIT --ledger keeps the named best-effort
       degrade (reconciliation UNAVAILABLE, server verdict unaffected)

Ledger reconciliation is BEST-EFFORT and honestly degraded: when the intent
ledger is absent/unreadable the server-presence verdict still runs (a naked
position is naked regardless of intent) and the reconciliation line says
UNAVAILABLE — it never fabricates intent rows or exits. Ledger-open rows the
server no longer lists are printed as mismatch rows (server-closed /
ledger-open) WITHOUT fabricating exit records — close-event reconciliation
belongs to the engine, not to this read-only verifier.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT / "src" / "forex_bot") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src" / "forex_bot"))
if str(REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "scripts"))

from rsi_v2.exit_ledger import active_ledger_rows  # noqa: E402

from ctrader_broker.client import BrokerClient  # noqa: E402
from ctrader_broker.errors import (  # noqa: E402
    BrokerProtocolError,
    BrokerUnavailableError,
)

logger = logging.getLogger("ayumi.ops.verify_position_sl")

#: Live intent ledger (card a10f24b3: absolute-anchor rule — the
#: REPO_ROOT/runs/tft-real-20261124 default was the DEAD prior forward-test
#: file; the live run's emission lands at the services root). An IMPLICIT
#: default that is absent/unreadable now refuses fail-closed (exit 5) —
#: never a vacuous silent reconciliation against a dead path.
DEFAULT_LEDGER = Path(
    "/home/ava-agent/services/ayumi-engine/data/rsi_v2/live/tft_trade_v1.jsonl"
)

#: Append-only sl_verify event rows (ops jsonl contract, card 88295aa0
#: lineage). Tests pass their own path (the repo data/ tree is production).
DEFAULT_EVENTS = REPO_ROOT / "data" / "ops" / "position_sl_verify_events.jsonl"

_LEDGER_ID_KEYS = ("position_id", "positionId", "trade_id", "tradeId", "id")
_LEDGER_SL_KEYS = ("sl_price", "sl", "stop_loss", "stopLoss")
_LEDGER_ENTRY_KEYS = ("entry_price", "entry", "price")
_LEDGER_SYMBOL_KEYS = ("symbol", "sym")
_LEDGER_OPEN_KEYS = ("exit_reason", "exit_reason_code", "status")

#: Currency max-loss keys (D3 floating-loss check; absent → the watchdog
#: reports the per-position check UNAVAILABLE, never fabricated).
_LEDGER_RISK_KEYS = ("risk_amount", "max_loss", "intended_max_loss", "risk_ccy")


def _as_float(value: Any) -> float | None:
    """Parse a float from JSON/Decimal-string wire values; None when absent."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_pid(value: Any) -> int | None:
    """Parse a position id (int or numeric string) → int, else None."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _first_key(row: dict, keys: tuple[str, ...]) -> Any:
    for key in keys:
        if key in row and row[key] is not None:
            return row[key]
    return None


def load_ledger_intents(path: Path) -> dict[int, dict]:
    """Read intent rows from a tft-style jsonl ledger → {position_id: intent}.

    Each intent carries ``sl_intended``, ``entry_price``, ``symbol`` and an
    ``open`` flag (exit_reason/status == "open", the truth-lie signature the
    incident exposed). Raises ``FileNotFoundError`` for a missing ledger —
    the caller degrades NAMED (never fabricates intents).
    """
    if not path.is_file():
        raise FileNotFoundError(f"intent ledger not found: {path}")
    intents: dict[int, dict] = {}
    with path.open("r", encoding="utf-8") as f:
        raw_rows = []
        for line_no, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                logger.warning("ledger %s line %d unparsable — skipped", path, line_no)
                continue
            if isinstance(row, dict):
                raw_rows.append(row)
        for row in active_ledger_rows(raw_rows):
            # Correction markers and the close rows they supersede are never intents.
            if row.get("event") in {"close_correction", "outcome_r_correction"}:
                continue
            pid = _as_pid(_first_key(row, _LEDGER_ID_KEYS))
            if pid is None:
                continue
            open_state = _first_key(row, _LEDGER_OPEN_KEYS)
            intents[pid] = {
                "sl_intended": _as_float(_first_key(row, _LEDGER_SL_KEYS)),
                "entry_price": _as_float(_first_key(row, _LEDGER_ENTRY_KEYS)),
                "symbol": _first_key(row, _LEDGER_SYMBOL_KEYS),
                "risk_amount": _as_float(_first_key(row, _LEDGER_RISK_KEYS)),
                "open": str(open_state).strip().lower() == "open"
                if open_state is not None
                else False,
            }
    return intents


def classify_position(row: dict) -> dict:
    """Classify ONE server positions() row → verifier verdict dict.

    Server truth fields: ``sl``/``tp`` absent/None/<=0 mean NO server-side
    protection (fail loud, never treat a 0 as a protective level). Symbol
    may render ``SYMBOL_1`` (symbol-dict gap) — position_id is the join key.
    """
    pid = _as_pid(row.get("position_id"))
    sl = _as_float(row.get("sl"))
    tp = _as_float(row.get("tp"))
    naked = sl is None or sl <= 0.0
    return {
        "position_id": pid,
        "symbol": row.get("symbol"),
        "side": row.get("side"),
        "volume_lots": _as_float(row.get("volume_lots")),
        "entry_price": _as_float(row.get("entry_price")),
        "sl_server": sl,
        "tp_server": tp,
        "unrealized_pnl": _as_float(row.get("unrealized_pnl")),
        "naked": naked,
        "sl_verified": not naked,
    }


#: Half-tick price tolerance for the intent match (5-digit FX tick is 1e-5
#: → half-tick 5e-6). Compared in EXACT decimal space: binary-float repr
#: noise (intended 1.0969349999999998 vs broker-quantized server 1.09693 —
#: the orchestrator-confirmed live defect) still matches its intent, while a
#: genuine displacement (>= 1 tick, e.g. 1.09650 vs 1.09693) does not.
#: Known limit: a symbol quoting coarser than 5 decimals whose server SL is
#: quantized past half of ITS tick reports a mismatch honestly (the
#: sl_matches_intent flag is informational; the naked verdict never uses it).
PRICE_MATCH_TOLERANCE = Decimal("0.000005")


def sl_intent_match(sl_server: float | None, sl_intended: float | None) -> bool | None:
    """True when the server SL equals the intent within half a tick.

    Decimal-space compare — immune to the exact-float-equality defect that
    marked semantically exact, broker-quantized SLs as mismatches live.
    ``None`` when either side is absent: intent-unknown is NOT a mismatch.
    """
    if sl_server is None or sl_intended is None:
        return None
    try:
        diff = abs(Decimal(str(sl_server)) - Decimal(str(sl_intended)))
    except (InvalidOperation, ValueError):
        return False
    return diff <= PRICE_MATCH_TOLERANCE


def reconcile(
    verdicts: list[dict], intents: dict[int, dict] | None
) -> tuple[list[dict], list[dict]]:
    """Attach intent reconciliation to verdicts; collect mismatch rows.

    Returns ``(reconciled, mismatches)``. A mismatch row is a ledger intent
    still marked open that the SERVER no longer lists (server-closed /
    ledger-open — the outage's truth-lie shape). Exit rows are NEVER
    fabricated for these; they are reported as mismatches only.
    ``intents=None`` (ledger unavailable) → every verdict carries
    ``reconciliation="unavailable"`` and the mismatch list stays empty.
    """
    if intents is None:
        for v in verdicts:
            v["reconciliation"] = "unavailable"
            v["sl_intended"] = None
            v["sl_matches_intent"] = None
        return verdicts, []
    mismatches: list[dict] = []
    for pid, intent in intents.items():
        if intent.get("open") and not any(v["position_id"] == pid for v in verdicts):
            mismatches.append(
                {
                    "position_id": pid,
                    "kind": "server_closed_ledger_open",
                    "symbol": intent.get("symbol"),
                    "sl_intended": intent.get("sl_intended"),
                }
            )
    for v in verdicts:
        intent = intents.get(v["position_id"])  # type: ignore[arg-type]
        if intent is None:
            v["reconciliation"] = "no_ledger_row"
            v["sl_intended"] = None
            v["sl_matches_intent"] = None
            continue
        sl_intended = intent.get("sl_intended")
        v["sl_intended"] = sl_intended
        v["reconciliation"] = "matched"
        v["sl_matches_intent"] = sl_intent_match(v["sl_server"], sl_intended)
    return verdicts, mismatches


def append_event_rows(path: Path, verdicts: list[dict], mismatches: list[dict]) -> Path:
    """Append ``event=sl_verify`` rows (append-only ops jsonl contract)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc).isoformat()
    with path.open("a", encoding="utf-8") as f:
        for v in verdicts:
            f.write(
                json.dumps(
                    {
                        "ts": now,
                        "source": "verify_position_sl",
                        "event": "sl_verify",
                        "position_id": v["position_id"],
                        "symbol": v["symbol"],
                        "side": v["side"],
                        "sl_intended": v.get("sl_intended"),
                        "sl_server": v["sl_server"],
                        "sl_verified": v["sl_verified"],
                        "naked": v["naked"],
                        "sl_matches_intent": v.get("sl_matches_intent"),
                        "reconciliation": v.get("reconciliation"),
                    }
                )
                + "\n"
            )
        for m in mismatches:
            f.write(
                json.dumps(
                    {
                        "ts": now,
                        "source": "verify_position_sl",
                        "event": "sl_verify_mismatch",
                        "position_id": m["position_id"],
                        "kind": m["kind"],
                        "symbol": m.get("symbol"),
                        "sl_intended": m.get("sl_intended"),
                    }
                )
                + "\n"
            )
    return path


def format_report(
    verdicts: list[dict],
    mismatches: list[dict],
    ledger_used: Path | None,
    as_of: str,
) -> str:
    """Human-readable run report (the naked set is the headline)."""
    naked = [v for v in verdicts if v["naked"]]
    lines: list[str] = [
        f"positions={len(verdicts)} naked={len(naked)} as_of={as_of} "
        f"source=broker-ipc(server truth)"
    ]
    for v in verdicts:
        lines.append(
            "[{pid}] {sym} {side} vol={vol} entry={entry} "
            "sl_server={sl} tp={tp} sl_verified={sv} naked={nk} "
            "sl_intended={si} sl_matches_intent={smi} reconciliation={rc}".format(
                pid=v["position_id"],
                sym=v.get("symbol"),
                side=v.get("side"),
                vol=v.get("volume_lots"),
                entry=v.get("entry_price"),
                sl=v["sl_server"],
                tp=v["tp_server"],
                sv=v["sl_verified"],
                nk=v["naked"],
                si=v.get("sl_intended"),
                smi=v.get("sl_matches_intent"),
                rc=v.get("reconciliation"),
            )
        )
    if naked:
        lines.append("NAKED SET (no server-side SL):")
        for v in naked:
            lines.append(
                f"  [{v['position_id']}] {v.get('symbol')} {v.get('side')} "
                f"entry={v.get('entry_price')} — IMMEDIATE ATTENTION REQUIRED"
            )
    else:
        lines.append("NAKED SET: empty (all open positions carry server-side SL)")
    if ledger_used is None:
        lines.append(
            "LEDGER RECONCILIATION: UNAVAILABLE (intent ledger not found — "
            "server-presence verdict unaffected; never fabricated)"
        )
    else:
        lines.append(
            f"LEDGER RECONCILIATION: matched={sum(1 for v in verdicts if v.get('reconciliation') == 'matched')} "
            f"mismatch={len(mismatches)} ledger={ledger_used}"
        )
        for m in mismatches:
            lines.append(
                f"  MISMATCH [{m['position_id']}] {m['kind']} "
                f"symbol={m.get('symbol')} sl_intended={m.get('sl_intended')} "
                "(reported only — exits are NOT fabricated by the verifier)"
            )
    return "\n".join(lines)


def run(
    argv: list[str] | None = None,
    *,
    out: Any = sys.stdout,
    client: BrokerClient | None = None,
) -> int:
    """Verifier entry point; returns the process exit code."""
    parser = argparse.ArgumentParser(
        description="Server-truth SL verifier (card 51f6e373 D1) — broker IPC only."
    )
    parser.add_argument("--ledger", type=Path, default=None,
                        help="intent ledger jsonl (default: live services-root "
                        "ledger — STRICT: an absent default refuses fail-closed "
                        "(exit 5); an explicit path keeps best-effort degrade)")
    parser.add_argument("--account", type=int, default=None,
                        help="broker account id; scope open positions to this roster")
    parser.add_argument("--events", type=Path, default=DEFAULT_EVENTS,
                        help="append-only sl_verify events jsonl")
    parser.add_argument("--socket", default=None,
                        help="broker unix socket path (default: configured)")
    parser.add_argument("--timeout-s", type=float, default=30.0,
                        help="broker IPC timeout (default 30; degraded feed safe)")
    parser.add_argument("--no-events", action="store_true",
                        help="skip appending sl_verify event rows")
    parser.add_argument("--json", action="store_true",
                        help="also print the machine-readable verdict JSON")
    args = parser.parse_args(argv)

    ledger_strict = args.ledger is None
    if args.ledger is None:
        args.ledger = DEFAULT_LEDGER

    if client is None:
        client = BrokerClient(args.socket, timeout_s=args.timeout_s)

    if args.account is None and os.environ.get("AYUMI_ROSTER_ACCOUNT"):
        try:
            args.account = int(os.environ["AYUMI_ROSTER_ACCOUNT"])
        except ValueError:
            print("CONFIG ERROR: AYUMI_ROSTER_ACCOUNT must be numeric", file=sys.stderr)
            return 2

    try:
        try:
            snap = client.positions(account_id=args.account)
        except TypeError:
            # Compatibility with narrow in-process BrokerClient doubles.
            snap = client.positions()
    except BrokerUnavailableError as exc:
        print(f"BROKER DOWN: stops unverified: {exc}", file=sys.stderr)
        return 3
    except BrokerProtocolError as exc:
        print(f"BROKER PROTOCOL ERROR ({exc.error_code}): {exc}", file=sys.stderr)
        return 4

    rows = snap.get("positions")
    if not isinstance(rows, list):
        print("BROKER PROTOCOL ERROR (E_BAD_REPLY): positions reply missing "
              "'positions' list — protocol violation", file=sys.stderr)
        return 4
    if args.account is not None:
        rows = [
            r for r in rows
            if isinstance(r, dict)
            and (r.get("account_id") is None
                 or str(r.get("account_id")) == str(args.account))
        ]
    verdicts = [classify_position(r) for r in rows if isinstance(r, dict)]

    try:
        intents: dict[int, dict] | None = load_ledger_intents(args.ledger)
        ledger_used: Path | None = args.ledger
    except FileNotFoundError as exc:
        if ledger_strict:
            # Card a10f24b3: an IMPLICIT dead/absent default ledger is a
            # typed fail-closed refusal — never a vacuous matched=0
            # mismatch=0 reconciliation against a dead file.
            print(
                f"LEDGER REFUSED (E_LEDGER_UNAVAILABLE): default intent "
                f"ledger absent/unreadable ({exc}) — refusing a silent "
                "no-op reconciliation; pass --ledger explicitly for the "
                "named best-effort degrade",
                file=sys.stderr,
            )
            return 5
        intents = None
        ledger_used = None
    except (NotADirectoryError, PermissionError, IsADirectoryError, OSError) as exc:
        if ledger_strict:
            print(
                f"LEDGER REFUSED (E_LEDGER_UNAVAILABLE): default intent "
                f"ledger unreadable ({exc}) — refusing a silent no-op "
                "reconciliation; pass --ledger explicitly for the named "
                "best-effort degrade",
                file=sys.stderr,
            )
            return 5
        intents = None
        ledger_used = None

    verdicts, mismatches = reconcile(verdicts, intents)

    if not args.no_events:
        append_event_rows(args.events, verdicts, mismatches)

    report = format_report(verdicts, mismatches, ledger_used, str(snap.get("as_of") or ""))
    print(report, file=out)
    if args.json:
        print(
            json.dumps(
                {
                    "naked": [v["position_id"] for v in verdicts if v["naked"]],
                    "positions": verdicts,
                    "mismatches": mismatches,
                    "ledger": str(ledger_used) if ledger_used else None,
                    "exit_code": 1 if any(v["naked"] for v in verdicts) else 0,
                },
                default=str,
            ),
            file=out,
        )
    return 1 if any(v["naked"] for v in verdicts) else 0


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    return run()


if __name__ == "__main__":
    sys.exit(main())
