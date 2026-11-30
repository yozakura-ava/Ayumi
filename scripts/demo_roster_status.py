#!/usr/bin/env python3
"""Demo roster status surface — ONE command → markdown + JSON status report.

Card efccc5b9 (sprint 2026-11-26-ava-ftmo-dreaming Phase 2, C7).

Report order (broker health is the PRIMARY line):

1. Broker health (CB1) — ``ctrader_broker.client.BrokerClient(
   default_socket_path()).status()``. Down is LOUD (mirrors
   ``broker_status_or_die()``: loud stderr line + exit 3) — no silent
   degrade. Surfaces the session_owner status_snapshot fields:
   connected / session_state / account_id / token TTL / feed subscribers.
2. Engine unit — ``systemctl --user is-active ayumi-demo-roster``
   (+ ``show -p SubState``).
3. Roster config — ``config/engines/slot-a/demo-roster.yaml``:
   enabled/disabled slot census + per-slot lines.
4. AME watched manifest — the canonical drop path
   ``config/engines/slot-a/watched/manifest.yaml`` when it exists
   (traced from ``src/forex_bot/ame_config_watcher.py`` consumers:
   ``ame_engine --config``); honest "no AME manifest" otherwise.
5. Per-strategy fills + win/loss — TradeLogger CSV journal
   (``logs/wave5_demo_paper/<stem>_<date>.csv``, written by
   ``forward_test_engine`` under the systemd unit's WorkingDirectory).
   No journal / no fills → honest zero-fill state. NO fabrication.
6. Daily DD vs FTMO limits — realized-PnL proxy vs the demo runner's
   explicit ``FTMOConfig(...)`` override (source module cited in the
   JSON; ``src/forex_bot/risk/ftmo_params.py`` dataclass defaults are
   the documented fallback). Daily window follows the risk guard's
   17:00 America/Toronto rollover (``risk_guard._TRADING_TZ``).
7. Credential probe verdict — last exit + age from
   ``data/ops/ctrader_credential_health.jsonl`` (probe log fallback).

Exit contract (cron-callable; simple and loud; checked in this order):
  0  healthy — broker reachable AND connected AND unit active AND probe ok
  3  broker down — module unavailable / socket error / status not connected
  1  credential probe failed (last exit_code != 0) or no probe record
  2  unit not active (inactive / failed / systemctl unavailable)

Honesty rule: every section renders an explicit not-available / zero
state when its source is missing. Nothing is invented — ever.

CLI:
    python3 scripts/demo_roster_status.py [--out MD] [--json JSON]
Default prints markdown to stdout. ``--out`` additionally writes the
markdown report; ``--json`` additionally writes the JSON report.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

REPO_ROOT = Path(__file__).resolve().parents[1]
for _p in (REPO_ROOT / "src", REPO_ROOT / "src" / "forex_bot"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

try:  # stdlib-only import chain (client.py import discipline)
    from ctrader_broker.client import BrokerClient
    from ctrader_broker.config import default_root, default_socket_path
except Exception:  # pragma: no cover — honest degrade in the broker section
    BrokerClient = None  # type: ignore[assignment]
    default_root = None  # type: ignore[assignment]
    default_socket_path = None  # type: ignore[assignment]

try:
    import yaml
except Exception:  # pragma: no cover — honest degrade in the yaml sections
    yaml = None  # type: ignore[assignment]

UNIT_NAME = "ayumi-demo-roster"
ROSTER_REL = Path("config/engines/slot-a/demo-roster.yaml")
AME_MANIFEST_REL = Path("config/engines/slot-a/watched/manifest.yaml")
# Card 3ebc5f12: --account <slot> retargets the whole surface at a
# second roster: config/engines/<slot>/demo-roster.yaml + the templated
# unit ayumi-demo-roster@<slot>.service. Default (no flag) = slot-a /
# ayumi-demo-roster, byte-identical behavior.
_ACCOUNT_RE = __import__("re").compile(r"^[a-z0-9][a-z0-9-]{0,63}$")


def roster_rel_for(account: str | None) -> Path:
    """Per-account roster yaml path (card 3ebc5f12)."""
    if not account:
        return ROSTER_REL
    if not _ACCOUNT_RE.fullmatch(account):
        raise ValueError(f"unsafe --account slot {account!r}")
    return Path("config/engines") / account / "demo-roster.yaml"


def ame_manifest_rel_for(account: str | None) -> Path:
    """Per-account AME watched manifest (falls back to the slot-a path)."""
    if not account:
        return AME_MANIFEST_REL
    if not _ACCOUNT_RE.fullmatch(account):
        raise ValueError(f"unsafe --account slot {account!r}")
    return Path("config/engines") / account / "watched/manifest.yaml"


def unit_name_for(account: str | None, primary_account_id: str | None = None) -> str:
    """Per-account unit name (card 3ebc5f12 + card 15e0c31a fallback).

    The primary roster runs as the PLAIN ``ayumi-demo-roster`` unit; only
    the second roster uses the systemd template instance
    ``ayumi-demo-roster@<slot>``. When ``account`` matches the broker's
    top-level IPC ``account_id`` (the primary account), fall back to the
    plain unit so ``--account <primary>`` no longer exits 2.
    """
    if not account:
        return UNIT_NAME
    # Primary match first: the broker's top-level account_id comes from IPC
    # status (not CLI-pattern-constrained) and must resolve to the plain unit.
    if primary_account_id and str(account) == str(primary_account_id):
        return UNIT_NAME
    if not _ACCOUNT_RE.fullmatch(account):
        raise ValueError(f"unsafe --account slot {account!r}")
    return f"{UNIT_NAME}@{account}"
FILLS_DIR_NAME = Path("logs/wave5_demo_paper")
#: systemd WorkingDirectory of ayumi-demo-roster.service (service checkout).
SERVICE_CWD_REL = Path("wt/36b7e91f-service")
#: Card eec90a23 AC1: the roster unit actually runs from the service
#: checkout at this host-absolute path (systemd WorkingDirectory, verified
#: via ``systemctl --user show ayumi-demo-roster -p WorkingDirectory``),
#: and TradeLogger writes ``logs/wave5_demo_paper`` relative to it. Kept
#: behind the candidate-roots list in ``find_fills_dir`` so repo-local
#: test runs (and other hosts) still resolve without it.
SERVICES_ROOT = Path("/home/<user>/services/ayumi-engine")
PROBE_JSONL_REL = Path("data/ops/ctrader_credential_health.jsonl")
PROBE_LOG_REL = Path("data/ops/ctrader_credential_probe.log")
RUNNER_REL = Path("src/forex_bot/run_wave5_paper_demo.py")
FTMO_PARAMS_REL = Path("src/forex_bot/risk/ftmo_params.py")
RISK_GUARD_REL = Path("src/forex_bot/adapters/ctrader/risk_guard.py")
#: risk_guard._TRADING_DAY_RESET_HOUR — daily-loss day runs 17:00 D → 17:00 D+1.
_TRADING_DAY_RESET_HOUR = 17
#: one daily 06:00Z probe cycle + slack before a passing probe reads stale.
PROBE_STALE_HOURS = 26.0

EXIT_OK, EXIT_PROBE, EXIT_UNIT, EXIT_BROKER = 0, 1, 2, 3


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


# ── path resolution ────────────────────────────────────────────────────────


def resolve_broker_root() -> Path:
    """Canonical broker root (AYUMI_BROKER_ROOT / compiled default)."""
    if default_root is not None:
        try:
            return Path(default_root())
        except Exception:
            pass
    return REPO_ROOT


def first_existing(*candidates: Path) -> Path | None:
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return None


# ── 1. broker health (PRIMARY) ─────────────────────────────────────────────


def probe_broker() -> dict[str, Any]:
    """PRIMARY line — CB1 broker status over its unix socket (fail-loud)."""
    if BrokerClient is None or default_socket_path is None:
        return {
            "available": False,
            "reachable": False,
            "connected": None,
            "socket": None,
            "error": "ctrader_broker module unavailable",
        }
    socket_path = default_socket_path()
    try:
        status = BrokerClient(socket_path).status()
    except Exception as exc:  # BrokerUnavailableError / BrokerProtocolError / OSError
        return {
            "available": False,
            "reachable": False,
            "connected": None,
            "socket": str(socket_path),
            "error": f"{type(exc).__name__}: {exc}",
        }
    token = status.get("token") or {}
    reconnect = status.get("reconnect") or {}
    feed = status.get("feed") or {}
    return {
        "available": True,
        "reachable": True,
        "connected": bool(status.get("connected")),
        "socket": str(socket_path),
        "session_state": status.get("session_state"),
        "account_id": status.get("account_id"),
        "token_ttl_s": token.get("ttl_s"),
        "token_expires_at": token.get("expires_at"),
        "reconnect_next_retry_s": reconnect.get("next_retry_in_s"),
        "feed_subscribers": feed.get("subscribers"),
        "error": None,
    }


# ── 2. engine unit ─────────────────────────────────────────────────────────


def unit_state(unit: str = UNIT_NAME) -> dict[str, Any]:
    try:
        proc = subprocess.run(
            ["systemctl", "--user", "is-active", unit],
            capture_output=True, text=True, timeout=10,
        )
        active_state = (proc.stdout or "").strip() or "unknown"
    except (OSError, subprocess.SubprocessError) as exc:
        return {
            "available": False,
            "unit": unit,
            "active_state": "unavailable",
            "sub_state": None,
            "error": f"{type(exc).__name__}: {exc}",
        }
    sub_state = None
    try:
        proc2 = subprocess.run(
            ["systemctl", "--user", "show", unit, "-p", "SubState", "--value"],
            capture_output=True, text=True, timeout=10,
        )
        sub_state = (proc2.stdout or "").strip() or None
    except (OSError, subprocess.SubprocessError):
        sub_state = None
    return {
        "available": True,
        "unit": unit,
        "active_state": active_state,
        "sub_state": sub_state,
        "error": None,
    }


# ── 3. roster config ───────────────────────────────────────────────────────


def load_roster_config(
    repo_root: Path, broker_root: Path, *, account: str | None = None,
) -> dict[str, Any]:
    roster_rel = roster_rel_for(account)
    path = first_existing(repo_root / roster_rel, broker_root / roster_rel)
    tried = [str(repo_root / roster_rel), str(broker_root / roster_rel)]
    if path is None:
        return {
            "available": False, "path": None, "searched": tried,
            "error": "roster yaml not found", "account": None,
            "transport": None, "starting_balance": None,
            "auto_enable_cap": None, "enabled_slots": 0,
            "disabled_slots": 0, "slots": [],
        }
    if yaml is None:
        return {
            "available": False, "path": str(path), "searched": tried,
            "error": "PyYAML unavailable", "account": None,
            "transport": None, "starting_balance": None,
            "auto_enable_cap": None, "enabled_slots": 0,
            "disabled_slots": 0, "slots": [],
        }
    try:
        doc = yaml.safe_load(path.read_text()) or {}
    except Exception as exc:
        return {
            "available": False, "path": str(path), "searched": tried,
            "error": f"{type(exc).__name__}: {exc}", "account": None,
            "transport": None, "starting_balance": None,
            "auto_enable_cap": None, "enabled_slots": 0,
            "disabled_slots": 0, "slots": [],
        }
    strategies = doc.get("strategies") or []
    slots = [
        {
            "candidate_id": s.get("candidate_id"),
            "family": s.get("family"),
            "symbol": s.get("symbol"),
            "tf": s.get("tf"),
            "enabled": bool(s.get("enabled")),
        }
        for s in strategies
        if isinstance(s, dict)
    ]
    return {
        "available": True,
        "path": str(path),
        "searched": tried,
        "error": None,
        "account": doc.get("account"),
        "transport": doc.get("transport"),
        "starting_balance": doc.get("starting_balance"),
        "auto_enable_cap": doc.get("auto_enable_cap"),
        "enabled_slots": sum(1 for s in slots if s["enabled"]),
        "disabled_slots": sum(1 for s in slots if not s["enabled"]),
        "slots": slots,
    }


# ── 4. AME watched manifest ────────────────────────────────────────────────


def load_ame_manifest(
    repo_root: Path, broker_root: Path, *, account: str | None = None,
) -> dict[str, Any]:
    """Watched slot manifest at its canonical drop path; honest none."""
    ame_rel = ame_manifest_rel_for(account)
    path = first_existing(broker_root / ame_rel, repo_root / ame_rel)
    searched = [str(broker_root / ame_rel), str(repo_root / ame_rel)]
    if path is None:
        return {
            "available": False, "path": None, "searched": searched,
            "error": None, "schema": None, "slot_count": 0, "slots": [],
        }
    if yaml is None:
        return {
            "available": False, "path": str(path), "searched": searched,
            "error": "PyYAML unavailable", "schema": None,
            "slot_count": 0, "slots": [],
        }
    try:
        doc = yaml.safe_load(path.read_text()) or {}
    except Exception as exc:
        return {
            "available": False, "path": str(path), "searched": searched,
            "error": f"{type(exc).__name__}: {exc}", "schema": None,
            "slot_count": 0, "slots": [],
        }
    slots = [
        {
            "slot_id": s.get("slot_id"),
            "symbol": s.get("symbol"),
            "timeframe": s.get("timeframe"),
            "strategy": s.get("strategy"),
            "enabled": bool(s.get("enabled")),
        }
        for s in (doc.get("slots") or [])
        if isinstance(s, dict)
    ]
    return {
        "available": True,
        "path": str(path),
        "searched": searched,
        "error": None,
        "schema": doc.get("schema"),
        "slot_count": len(slots),
        "slots": slots,
    }


# ── 5. fills journal ───────────────────────────────────────────────────────


def find_fills_dir(repo_root: Path, broker_root: Path) -> tuple[Path | None, list[str]]:
    """First existing candidate wins (deterministic precedence, no
    double-counting across roots):

    1. ``AYUMI_DEMO_TRADE_LOGS`` env override (ops/test escape hatch).
    2. ``<SERVICES_ROOT>/logs/wave5_demo_paper`` — the live systemd
       WorkingDirectory of ayumi-demo-roster.service (card eec90a23 AC1).
    3. ``<broker_root>/wt/36b7e91f-service/logs/wave5_demo_paper`` —
       legacy service-checkout root.
    4. ``<repo_root>/logs/wave5_demo_paper`` — repo-local fallback.

    Returns ``(None, searched)`` when no root exists — callers must
    render an honest no-journal state, never fabricated fills.
    """
    env = (os.environ.get("AYUMI_DEMO_TRADE_LOGS") or "").strip()
    candidates: list[Path] = []
    if env:
        candidates.append(Path(env))
    candidates.append(SERVICES_ROOT / FILLS_DIR_NAME)
    # Legacy: systemd unit ran with WorkingDirectory=<broker_root>/wt/36b7e91f-service.
    candidates.append(broker_root / SERVICE_CWD_REL / FILLS_DIR_NAME)
    candidates.append(repo_root / FILLS_DIR_NAME)
    searched = [str(c) for c in candidates]
    for candidate in candidates:
        if candidate.is_dir():
            return candidate, searched
    return None, searched


def empty_fills(searched: list[str], reason: str) -> dict[str, Any]:
    return {
        "available": False, "path": None, "searched": searched,
        "reason": reason, "csv_files": 0, "fills": 0, "open": 0,
        "closed": 0, "wins": 0, "losses": 0, "total_pnl": 0.0,
        "per_strategy": [], "daily": {}, "rows_unparseable": 0,
    }


def read_fills(fills_dir: Path) -> dict[str, Any]:
    """Aggregate TradeLogger CSVs per strategy_id (win = closed_pnl > 0,
    loss = closed_pnl <= 0 among closed rows — mirrors
    ``TradeLogger.get_summary`` semantics)."""
    csv_paths = sorted(fills_dir.glob("*.csv"))
    per: dict[str, dict[str, Any]] = {}
    daily: dict[str, dict[str, Any]] = {}
    totals = {"fills": 0, "open": 0, "closed": 0, "wins": 0, "losses": 0,
              "total_pnl": 0.0, "rows_unparseable": 0}
    tz = _trading_tz()
    for path in csv_paths:
        try:
            handle = path.open(newline="")
        except OSError as exc:
            totals["rows_unparseable"] += 1
            continue
        with handle:
            for row in csv.DictReader(handle):
                totals["fills"] += 1
                sid = (row.get("strategy_id") or "").strip() or path.stem
                agg = per.setdefault(sid, {"fills": 0, "closed": 0, "wins": 0,
                                           "losses": 0, "pnl": 0.0})
                agg["fills"] += 1
                if (row.get("status") or "") != "closed":
                    totals["open"] += 1
                    continue
                try:
                    pnl = float(row.get("closed_pnl") or 0.0)
                except (TypeError, ValueError):
                    totals["rows_unparseable"] += 1
                    continue
                agg["closed"] += 1
                agg["pnl"] += pnl
                totals["closed"] += 1
                totals["total_pnl"] += pnl
                if pnl > 0:
                    agg["wins"] += 1
                    totals["wins"] += 1
                else:
                    agg["losses"] += 1
                    totals["losses"] += 1
                day_label = _trading_day_label(row.get("timestamp"), tz)
                if day_label is not None:
                    bucket = daily.setdefault(day_label, {"closed": 0, "pnl": 0.0})
                    bucket["closed"] += 1
                    bucket["pnl"] += pnl
    return {
        "available": True,
        "path": str(fills_dir),
        "searched": [str(fills_dir)],
        "reason": None,
        "csv_files": len(csv_paths),
        "fills": totals["fills"],
        "open": totals["open"],
        "closed": totals["closed"],
        "wins": totals["wins"],
        "losses": totals["losses"],
        "total_pnl": round(totals["total_pnl"], 2),
        "per_strategy": [
            {"strategy_id": sid, **vals} for sid, vals in sorted(per.items())
        ],
        "daily": daily,
        "rows_unparseable": totals["rows_unparseable"],
    }


# ── trading-day window (risk guard semantics) ──────────────────────────────


def _trading_tz() -> Any:
    """17:00 America/Toronto rollover — risk_guard._TRADING_TZ semantics."""
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo("America/Toronto")
    except Exception:  # pragma: no cover — degrade to UTC, flagged in JSON
        return timezone.utc


def _trading_day_label(ts_raw: Any, tz: Any) -> str | None:
    """Trading-day label: local date, rolled back one day before 17:00 local
    (the daily-loss day runs 17:00 D → 17:00 D+1; risk_guard
    _TRADING_DAY_RESET_HOUR)."""
    if not ts_raw:
        return None
    try:
        ts = datetime.fromisoformat(str(ts_raw))
    except ValueError:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    local = ts.astimezone(tz)
    label = local.date()
    if local.hour < _TRADING_DAY_RESET_HOUR:
        label = label - timedelta(days=1)
    return label.isoformat()


# ── 6. FTMO limits + daily DD ──────────────────────────────────────────────


def read_ftmo_limits(repo_root: Path) -> dict[str, Any]:
    """Real values, traced: the demo runner's explicit FTMOConfig override
    first; risk/ftmo_params.py dataclass defaults as documented fallback."""
    runner = repo_root / RUNNER_REL
    if runner.exists():
        try:
            text = runner.read_text(errors="replace")
        except OSError:
            text = ""
        match = re.search(r"FTMOConfig\((.*?)\)", text, re.S)
        if match:
            block = match.group(1)

            def _num(key: str, cast: Callable[[str], Any] = float) -> Any:
                found = re.search(rf"\b{key}\s*=\s*([0-9.eE+-]+)", block)
                try:
                    return cast(found.group(1)) if found else None
                except ValueError:
                    return None

            daily = _num("daily_loss_limit_pct")
            total = _num("total_drawdown_limit_pct")
            trades = _num("max_trades_per_day", int)
            positions = _num("max_positions", int)
            if None not in (daily, total, trades, positions):
                return {
                    "available": True,
                    "daily_loss_limit_pct": daily,
                    "total_drawdown_limit_pct": total,
                    "max_trades_per_day": trades,
                    "max_concurrent_positions": positions,
                    "source": f"{RUNNER_REL} FTMOConfig(...) override (demo roster runner)",
                    "note": f"dataclass defaults live in {FTMO_PARAMS_REL}",
                    "error": None,
                }
    try:
        from risk.ftmo_params import (
            FTMO_DAILY_DD_LIMIT_PCT,
            FTMO_MAX_CONCURRENT_POSITIONS,
            FTMO_MAX_TRADES_PER_DAY,
            FTMO_TOTAL_DD_LIMIT_PCT,
        )
    except Exception as exc:
        return {
            "available": False,
            "daily_loss_limit_pct": None,
            "total_drawdown_limit_pct": None,
            "max_trades_per_day": None,
            "max_concurrent_positions": None,
            "source": None,
            "note": None,
            "error": f"FTMO limits unavailable: {type(exc).__name__}: {exc}",
        }
    return {
        "available": True,
        "daily_loss_limit_pct": FTMO_DAILY_DD_LIMIT_PCT,
        "total_drawdown_limit_pct": FTMO_TOTAL_DD_LIMIT_PCT,
        "max_trades_per_day": FTMO_MAX_TRADES_PER_DAY,
        "max_concurrent_positions": FTMO_MAX_CONCURRENT_POSITIONS,
        "source": f"{FTMO_PARAMS_REL} FTMOConfig dataclass defaults "
                  f"(runner override not parseable)",
        "note": None,
        "error": None,
    }


def compute_dd(
    fills: dict[str, Any],
    starting_balance: Any,
    limits: dict[str, Any],
    now: datetime,
) -> dict[str, Any]:
    """Realized-PnL DD proxy vs the roster's starting balance, grouped by
    the risk guard's trading day. Honest not-available without inputs."""
    today_label = _now_trading_day_label(now)
    base = {
        "available": False,
        "reason": None,
        "basis": "realized PnL vs roster starting_balance (proxy — not equity-curve)",
        "daily_window": {
            "tz": "America/Toronto",
            "reset_hour_local": 17,
            "label": today_label,
            "source": f"{RISK_GUARD_REL} _TRADING_TZ/_TRADING_DAY_RESET_HOUR",
        },
        "today_utc": now.date().isoformat(),
        "daily_closed_trades": None,
        "daily_realized_pnl": None,
        "daily_dd_pct": None,
        "daily_dd_breach": None,
        "daily_trades_breach": None,
        "total_realized_pnl": None,
        "total_dd_pct": None,
        "total_dd_breach": None,
        "limits": {
            k: limits.get(k)
            for k in ("daily_loss_limit_pct", "total_drawdown_limit_pct",
                      "max_trades_per_day", "max_concurrent_positions")
        },
        "limits_source": limits.get("source"),
    }
    if not fills.get("available"):
        base["reason"] = "no fills journal — nothing to measure"
        return base
    if starting_balance is None:
        base["reason"] = "starting_balance unknown (roster config unavailable)"
        return base
    try:
        balance = float(starting_balance)
    except (TypeError, ValueError):
        base["reason"] = f"starting_balance not numeric: {starting_balance!r}"
        return base
    if not limits.get("available"):
        base["reason"] = f"FTMO limits unavailable ({limits.get('error')})"
        return base
    if balance <= 0:
        base["reason"] = f"starting_balance not positive: {balance}"
        return base

    today = (fills.get("daily") or {}).get(today_label) or {"closed": 0, "pnl": 0.0}
    daily_dd_pct = max(0.0, -today["pnl"]) / balance * 100.0
    total_dd_pct = max(0.0, -fills["total_pnl"]) / balance * 100.0
    daily_limit_pct = float(limits["daily_loss_limit_pct"]) * 100.0
    total_limit_pct = float(limits["total_drawdown_limit_pct"]) * 100.0
    max_trades = int(limits["max_trades_per_day"])
    base.update(
        available=True,
        daily_closed_trades=today["closed"],
        daily_realized_pnl=round(today["pnl"], 2),
        daily_dd_pct=round(daily_dd_pct, 3),
        daily_dd_breach=daily_dd_pct > daily_limit_pct,
        daily_trades_breach=today["closed"] > max_trades,
        total_realized_pnl=fills["total_pnl"],
        total_dd_pct=round(total_dd_pct, 3),
        total_dd_breach=total_dd_pct > total_limit_pct,
    )
    return base


def _now_trading_day_label(now: datetime) -> str:
    tz = _trading_tz()
    local = now.astimezone(tz)
    label = local.date()
    if local.hour < 17:
        label = label - timedelta(days=1)
    return label.isoformat()


# ── 7. credential probe ────────────────────────────────────────────────────


def probe_verdict(broker_root: Path, now: datetime) -> dict[str, Any]:
    jsonl_path = broker_root / PROBE_JSONL_REL
    log_path = broker_root / PROBE_LOG_REL
    out: dict[str, Any] = {
        "jsonl_path": str(jsonl_path),
        "log_path": str(log_path),
        "last_exit_code": None,
        "last_status": None,
        "last_timestamp": None,
        "age_hours": None,
        "stale_after_hours": PROBE_STALE_HOURS,
        "verdict": "missing",
        "error": None,
    }
    record: dict[str, Any] | None = None
    if jsonl_path.exists():
        for line in jsonl_path.read_text(errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)  # last valid line wins
            except json.JSONDecodeError:
                continue
    if record is None and log_path.exists():
        for line in reversed(log_path.read_text(errors="replace").splitlines()):
            found = re.search(r"Probe complete: status=(\S+) exit_code=(\d+)", line)
            if found:
                record = {"status": found.group(1), "exit_code": int(found.group(2)),
                          "timestamp": None}
                break
    if record is None:
        return out  # verdict stays "missing" — loud, no fabrication
    ts = record.get("timestamp")
    age_hours = None
    if ts:
        try:
            parsed = datetime.fromisoformat(str(ts))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            age_hours = (now - parsed).total_seconds() / 3600.0
        except (ValueError, TypeError, OSError):
            age_hours = None
    exit_code = record.get("exit_code")
    out["last_exit_code"] = exit_code
    out["last_status"] = record.get("status")
    out["last_timestamp"] = ts
    out["age_hours"] = round(age_hours, 2) if age_hours is not None else None
    if exit_code != 0:
        out["verdict"] = "failed"
    elif age_hours is not None and age_hours > PROBE_STALE_HOURS:
        out["verdict"] = "stale"  # noted loudly, NOT fatal (see runbook)
    else:
        out["verdict"] = "ok"
    return out


# ── aggregation ────────────────────────────────────────────────────────────


def collect_status(
    *,
    repo_root: Path | None = None,
    broker_root: Path | None = None,
    now: datetime | None = None,
    probe_broker_fn: Callable[[], dict[str, Any]] | None = None,
    unit_fn: Callable[[str], dict[str, Any]] | None = None,
    account: str | None = None,
    unit_override: str | None = None,
) -> dict[str, Any]:
    now = now or _utcnow()
    repo_root = repo_root or REPO_ROOT
    broker_root = broker_root or resolve_broker_root()

    broker = (probe_broker_fn or probe_broker)()
    # Card 15e0c31a: the primary account (broker IPC top-level account_id)
    # runs as the plain unit — fall back to it instead of assuming the
    # template instance for every --account value; explicit --unit wins.
    primary_account_id = broker.get("account_id") if broker.get("available") else None
    unit_name = unit_override or unit_name_for(account, primary_account_id)
    unit = (unit_fn or unit_state)(unit_name)
    roster = load_roster_config(repo_root, broker_root, account=account)
    ame = load_ame_manifest(repo_root, broker_root, account=account)
    fills_dir, searched = find_fills_dir(repo_root, broker_root)
    fills = read_fills(fills_dir) if fills_dir else empty_fills(searched, "no trade journal found")
    limits = read_ftmo_limits(repo_root)
    dd = compute_dd(fills, roster.get("starting_balance"), limits, now)
    probe = probe_verdict(broker_root, now)

    if not broker["available"] or not broker["connected"]:
        exit_code = EXIT_BROKER
    elif probe["verdict"] in ("failed", "missing"):
        exit_code = EXIT_PROBE
    elif unit.get("active_state") != "active":
        exit_code = EXIT_UNIT
    else:
        exit_code = EXIT_OK

    return {
        "schema": "demo_roster_status/1",
        "card": "efccc5b9",
        "account_slot": account,
        "generated_at": now.isoformat(),
        "verdict": "healthy" if exit_code == EXIT_OK else "unhealthy",
        "exit_code": exit_code,
        "broker": broker,
        "unit": unit,
        "roster_config": roster,
        "ame_manifest": ame,
        "fills": fills,
        "ftmo_limits": limits,
        "daily_dd": dd,
        "credential_probe": probe,
        "paths": {"repo_root": str(repo_root), "broker_root": str(broker_root)},
    }


# ── markdown rendering ─────────────────────────────────────────────────────


def _fmt(v: Any) -> str:
    return "n/a" if v is None else str(v)


def _secs(v: Any) -> str:
    return "n/a" if v is None else f"{v}s"


def render_markdown(report: dict[str, Any]) -> str:
    lines: list[str] = []
    broker = report["broker"]
    unit = report["unit"]
    roster = report["roster_config"]
    ame = report["ame_manifest"]
    fills = report["fills"]
    limits = report["ftmo_limits"]
    dd = report["daily_dd"]
    probe = report["credential_probe"]

    lines.append(f"# Demo roster status — {_fmt(report['generated_at'])}")
    lines.append("")

    # PRIMARY: broker health
    if broker["available"] and broker["connected"]:
        lines.append("## Broker health (PRIMARY): CONNECTED")
        lines.append(f"- socket: `{_fmt(broker['socket'])}`")
        lines.append(f"- reachable: yes / connected: yes / session_state: {_fmt(broker.get('session_state'))}")
        lines.append(f"- account: {_fmt(broker.get('account_id'))} / token TTL: {_fmt(broker.get('token_ttl_s'))}s"
                     f" (expires {_fmt(broker.get('token_expires_at'))})")
        lines.append(f"- feed subscribers: {_fmt(broker.get('feed_subscribers'))}"
                     f" / reconnect next_retry_in: {_secs(broker.get('reconnect_next_retry_s'))}")
    else:
        lines.append("## Broker health (PRIMARY): DOWN")
        lines.append(f"- **BROKER DOWN: {_fmt(broker.get('error'))}** (mirrors broker_status_or_die exit 3)")
        lines.append(f"- socket: `{_fmt(broker.get('socket'))}` / reachable: {broker.get('reachable')}")
    lines.append("")

    lines.append(f"## Engine unit (systemd --user): `{unit['unit']}`")
    if unit.get("active_state") == "active":
        lines.append(f"- state: **active** (SubState: {_fmt(unit.get('sub_state'))})")
    else:
        lines.append(f"- state: **{_fmt(unit.get('active_state'))}** (SubState: {_fmt(unit.get('sub_state'))})"
                     + (f" — {_fmt(unit.get('error'))}" if unit.get("error") else ""))
    lines.append("")

    lines.append("## Roster config")
    if roster["available"]:
        lines.append(f"- source: `{roster['path']}` (account {_fmt(roster.get('account'))},"
                     f" transport {_fmt(roster.get('transport'))},"
                     f" auto_enable_cap {_fmt(roster.get('auto_enable_cap'))},"
                     f" starting_balance {_fmt(roster.get('starting_balance'))})")
        lines.append(f"- slots: {roster['enabled_slots']} enabled / {roster['disabled_slots']} disabled"
                     f" (total {len(roster['slots'])})")
        for slot in roster["slots"]:
            mark = "x" if slot["enabled"] else " "
            lines.append(f"  - [{mark}] {_fmt(slot['candidate_id'])} — {_fmt(slot['family'])}"
                         f" {_fmt(slot['symbol'])} {_fmt(slot['tf'])}")
    else:
        lines.append(f"- NOT AVAILABLE ({_fmt(roster.get('error'))}); searched: "
                     + ", ".join(f"`{p}`" for p in roster.get("searched", [])))
    lines.append("")

    lines.append("## AME watched manifest")
    if ame["available"]:
        lines.append(f"- source: `{ame['path']}` (schema {_fmt(ame.get('schema'))})")
        lines.append(f"- slots: {ame['slot_count']}")
        for slot in ame["slots"]:
            mark = "x" if slot["enabled"] else " "
            lines.append(f"  - [{mark}] {_fmt(slot['slot_id'])} — {_fmt(slot['strategy'])}"
                         f" {_fmt(slot['symbol'])} tf={_fmt(slot['timeframe'])}")
    else:
        reason = _fmt(ame.get("error")) if ame.get("error") else "no AME manifest"
        lines.append(f"- {reason}; searched: " + ", ".join(f"`{p}`" for p in ame.get("searched", [])))
    lines.append("")

    lines.append("## Per-strategy fills + win/loss")
    if fills["available"]:
        lines.append(f"- journal: `{fills['path']}` ({fills['csv_files']} CSV file(s))")
        if fills["per_strategy"]:
            lines.append("")
            lines.append("| strategy | fills | closed | wins | losses | pnl |")
            lines.append("|---|---|---|---|---|---|")
            for row in fills["per_strategy"]:
                lines.append(
                    f"| {_fmt(row['strategy_id'])} | {row['fills']} | {row['closed']}"
                    f" | {row['wins']} | {row['losses']} | {row['pnl']} |"
                )
        else:
            lines.append("- journal present but contains 0 fill rows")
        lines.append(f"- totals: fills {fills['fills']} (open {fills['open']},"
                     f" closed {fills['closed']}) — wins {fills['wins']} /"
                     f" losses {fills['losses']} / pnl {fills['total_pnl']}")
        if fills["rows_unparseable"]:
            lines.append(f"- ⚠ rows skipped (unparseable pnl): {fills['rows_unparseable']}")
    else:
        lines.append(f"- NO TRADE JOURNAL — zero fills recorded (honest, no fabrication)")
        lines.append(f"- reason: {_fmt(fills.get('reason'))}; searched: "
                     + ", ".join(f"`{p}`" for p in fills.get("searched", [])))
    lines.append("")

    lines.append("## Daily DD vs FTMO limits")
    if limits["available"]:
        lines.append(
            f"- limits: daily {float(limits['daily_loss_limit_pct']) * 100:.1f}% /"
            f" total {float(limits['total_drawdown_limit_pct']) * 100:.1f}% /"
            f" max {limits['max_trades_per_day']} trades/day /"
            f" max {limits['max_concurrent_positions']} concurrent"
        )
        lines.append(f"- limits source: `{limits['source']}`")
    else:
        lines.append(f"- limits NOT AVAILABLE: {_fmt(limits.get('error'))}")
    window = dd.get("daily_window") or {}
    lines.append(f"- daily window: trading day {window.get('label')} (17:00 America/Toronto rollover,"
                 f" per `{window.get('source')}`)")
    if dd["available"]:
        lines.append(f"- today: {dd['daily_closed_trades']} closed trade(s),"
                     f" realized pnl {dd['daily_realized_pnl']} → daily DD {dd['daily_dd_pct']}%"
                     f" (limit {float(limits['daily_loss_limit_pct']) * 100:.1f}%)"
                     + (" — **BREACH**" if dd["daily_dd_breach"] else ""))
        lines.append(f"- trades/day: {dd['daily_closed_trades']} / {limits['max_trades_per_day']}"
                     + (" — **BREACH**" if dd["daily_trades_breach"] else ""))
        lines.append(f"- total: realized pnl {dd['total_realized_pnl']} → total DD {dd['total_dd_pct']}%"
                     f" (limit {float(limits['total_drawdown_limit_pct']) * 100:.1f}%)"
                     + (" — **BREACH**" if dd["total_dd_breach"] else ""))
    else:
        lines.append(f"- DD: NOT AVAILABLE ({_fmt(dd.get('reason'))})")
    lines.append("")

    lines.append("## Credential probe")
    if probe["verdict"] == "missing":
        lines.append("- **NO PROBE RECORD** — credential health unverified (counts as failed probe)")
        lines.append(f"- searched: `{probe['jsonl_path']}`, `{probe['log_path']}`")
    else:
        verdict_mark = {"ok": "ok", "stale": "STALE (passed but old)", "failed": "FAILED"}.get(
            probe["verdict"], probe["verdict"])
        lines.append(
            f"- last probe: {_fmt(probe['last_timestamp'])} exit {_fmt(probe['last_exit_code'])}"
            f" status {_fmt(probe['last_status'])} (age {_fmt(probe['age_hours'])}h)"
            f" → verdict **{verdict_mark}**"
        )
        if probe["verdict"] == "failed":
            lines.append(f"- **PROBE FAILED** (exit {_fmt(probe['last_exit_code'])}) — see `{probe['log_path']}`")
    lines.append("")

    lines.append(f"## Verdict: **{report['verdict'].upper()}** (exit {report['exit_code']})")
    lines.append("")
    return "\n".join(lines)


# ── CLI ────────────────────────────────────────────────────────────────────


def _loud_stderr(report: dict[str, Any]) -> None:
    """Mirror broker_status_or_die loudness on every nonzero path."""
    code = report["exit_code"]
    if code == EXIT_BROKER:
        print(f"BROKER DOWN: {_fmt(report['broker'].get('error'))}", file=sys.stderr)
    elif code == EXIT_PROBE:
        probe = report["credential_probe"]
        print(
            f"CREDENTIAL PROBE {probe['verdict'].upper()}: "
            f"last exit {_fmt(probe.get('last_exit_code'))} status {_fmt(probe.get('last_status'))}",
            file=sys.stderr,
        )
    elif code == EXIT_UNIT:
        unit = report["unit"]
        print(
            f"UNIT NOT ACTIVE: {unit['unit']} state={_fmt(unit.get('active_state'))}"
            f" sub={_fmt(unit.get('sub_state'))}",
            file=sys.stderr,
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Demo roster status surface: one command → markdown + JSON report (card efccc5b9)."
    )
    parser.add_argument("--out", metavar="MD_PATH", default=None,
                        help="also write the markdown report here (default: stdout only)")
    parser.add_argument("--json", metavar="JSON_PATH", default=None,
                        help="also write the JSON report here")
    parser.add_argument("--account", metavar="SLOT", default=None,
                        help=("target a second roster: config/engines/<SLOT>/"
                              "demo-roster.yaml + unit ayumi-demo-roster@<SLOT> "
                              "(default: slot-a / ayumi-demo-roster, unchanged; "
                              "card 3ebc5f12)"))
    parser.add_argument("--unit", metavar="UNIT", default=None,
                        help=("override the systemd unit name outright "
                              "(card 15e0c31a; default: plain unit for the "
                              "broker's primary account id, template "
                              "instance otherwise)"))
    args = parser.parse_args(argv)
    if args.account:
        try:
            roster_rel_for(args.account)
        except ValueError as exc:
            print(f"FATAL: {exc}", file=sys.stderr)
            return EXIT_UNIT

    report = collect_status(repo_root=REPO_ROOT, account=args.account,
                            unit_override=args.unit)
    markdown = render_markdown(report)

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(markdown)
    else:
        print(markdown, end="")
    if args.json:
        json_path = Path(args.json)
        json_path.parent.mkdir(parents=True, exist_ok=True)
        json_path.write_text(json.dumps(report, indent=2) + "\n")

    if report["exit_code"] != EXIT_OK:
        _loud_stderr(report)
    return report["exit_code"]


if __name__ == "__main__":
    sys.exit(main())
