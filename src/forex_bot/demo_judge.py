"""Wave-5 demo-judge subsystem (card 8a5394f9).

Per-strategy trade persistence for the wave-5 cTrader demo engine plus a
mechanical demotion judge (R1-R5) enforced in-engine and re-derivable
read-only via ``scripts/demo_judge.py``.

Activation (see :func:`demo_gate`) is deliberately narrow: only the
non-blend, live-mode engine running with the wave-5 demo ``log_dir``
(``logs/wave5_demo_paper`` — set by ``src/forex_bot/run_wave5_paper_demo.py``)
picks the subsystem up. The blend engine (``blend_mode=True``) and every
other context — including ordinary tests — keep the legacy heartbeat path
(``data/heartbeat_trading.json``) and zero demo overhead. Nothing in this
module ever raises into the trading path: the engine wraps every hook in
try/except and treats demo failures as non-fatal.

Frozen schema contract (mission-control UI depends on the exact paths and
shapes — do NOT rename or reshape):

1. ``logs/wave5_demo_paper/trades.jsonl`` — one JSON object per line,
   appended on fill and close::
   {"ts": iso8601-utc, "event": "fill"|"close", "strategy": "<candidate_id>",
    "symbol": "XAUUSD", "side": "buy"|"sell", "lots": float,
    "entry": float|null, "exit": float|null, "pnl_usd": float|null,
    "balance_after": float|null, "position_id": str|null,
    "signal_id": str|null}
2. ``data/demo_judge/state.json`` — atomic write (m2)
3. ``data/demo_judge/receipts.jsonl`` — append-only (m2)
4. ``data/demo_judge/disable.json`` — list of disabled candidate_ids the
   engine re-reads at each bar close (m2)

DELEG-REF: 8a5394f9-e51f-4bc6-8887-8a46c2221b8c
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

DEMO_LOG_DIR = "logs/wave5_demo_paper"
DEFAULT_CONFIG_PATH = "config/demo_judge.yaml"
CONFIG_PATH_ENV = "AYUMI_DEMO_JUDGE_CONFIG"

# Defaults mirror config/demo_judge.yaml (m2); the config file, when present,
# deep-merges over these so a missing file is never a failure.
DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "heartbeat_path": f"{DEMO_LOG_DIR}/heartbeat.json",
    "trades_path": f"{DEMO_LOG_DIR}/trades.jsonl",
    "state_path": "data/demo_judge/state.json",
    "receipts_path": "data/demo_judge/receipts.jsonl",
    "disable_path": "data/demo_judge/disable.json",
    "meta_path": "data/demo_judge/meta.json",
    "baseline_usd": 10000.0,
    "profiles": [
        "data/bqes2/2026-10-26-strategy-production/run_summary.json",
        "data/bqes2/2026-11-02-wave5-confluence/run_summary.json",
    ],
    "rules": {
        "r1_consec_losing_days": 5,
        "r2_strategy_dd_pct": 6.0,
        "r3_min_closed_trades": 30,
        "r3_win_rate_buffer": 0.15,
        "r4_flag_days": 30,
        "r5_account_daily_loss_pct": 2.5,
    },
    # Activation gate (see demo_gate): the wave-5 demo runner is the only
    # engine whose ForwardTestConfig.log_dir equals DEMO_LOG_DIR. Set to null
    # in the config to gate on live_mode + non-blend alone.
    "require_log_dir": DEMO_LOG_DIR,
}


def utc_now_iso(now: Optional[datetime] = None) -> str:
    """iso8601 UTC timestamp with timezone, per the frozen schema ``ts`` shape."""
    dt = now or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def load_demo_config(config_path: Optional[str] = None) -> dict[str, Any]:
    """Load demo-judge config: defaults deep-merged with the yaml file.

    Missing file or env-unset path is fine — defaults are returned so the
    engine can activate with zero local configuration. A malformed yaml file
    raises (caller wraps in try/except and falls back to legacy behavior).
    """
    path = config_path or os.environ.get(CONFIG_PATH_ENV) or DEFAULT_CONFIG_PATH
    cfg: dict[str, Any] = json.loads(json.dumps(DEFAULTS))  # deep copy
    try:
        import yaml

        with open(path, "r", encoding="utf-8") as f:
            user = yaml.safe_load(f) or {}
    except FileNotFoundError:
        return cfg
    if not isinstance(user, dict):
        return cfg
    for key, value in user.items():
        if isinstance(value, dict) and isinstance(cfg.get(key), dict):
            cfg[key].update(value)
        else:
            cfg[key] = value
    return cfg


def demo_gate(config: Any, blend_mode: bool, cfg: dict[str, Any]) -> bool:
    """Decide whether THIS engine instance is the wave-5 demo engine.

    True only when: not blend mode, live mode, log_dir matches the wave-5
    demo dir (unless ``require_log_dir`` is null), and the config is enabled.
    The blend engine and pytest-constructed engines fail at least one of
    these, so they keep byte-identical legacy behavior.
    """
    if blend_mode:
        return False
    if not getattr(config, "live_mode", False):
        return False
    required_log_dir = cfg.get("require_log_dir")
    if required_log_dir and getattr(config, "log_dir", "") != required_log_dir:
        return False
    return bool(cfg.get("enabled", True))


def append_jsonl(path: str, row: dict[str, Any]) -> None:
    """Append one JSON object per line, creating parent dirs as needed."""
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(row, default=str) + "\n")


def _num(value: Any) -> Optional[float]:
    try:
        if value is None:
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _direction_to_side(direction: Any) -> str:
    """TradeDirection → frozen-schema side. "unknown" is honest for the
    impossible NEUTRAL/unmapped fill rather than a silently-wrong side."""
    val = str(getattr(direction, "value", direction) or "").lower()
    if val == "long":
        return "buy"
    if val == "short":
        return "sell"
    return "unknown"


def _event_ts(candidate: Any, now: Optional[datetime]) -> datetime:
    if isinstance(candidate, datetime):
        return candidate if candidate.tzinfo else candidate.replace(tzinfo=timezone.utc)
    return now or datetime.now(timezone.utc)


def trade_fill_event(result: Any, now: Optional[datetime] = None) -> dict[str, Any]:
    """Build a frozen-schema ``fill`` row from an engine execution result.

    ``result`` is the object the engine passes to ``_on_trade_executed``
    (attributes: ``order``, ``position``, ``signal``). All reads are
    getattr-guarded so synthetic test doubles work without engine imports.
    """
    signal = getattr(result, "signal", None)
    position = getattr(result, "position", None)
    strategy = (getattr(signal, "strategy_id", "") or "") if signal is not None else ""
    ts = _event_ts(getattr(signal, "timestamp", None) if signal is not None else None, now)
    signal_id: Optional[str] = None
    if signal is not None:
        stamp = ""
        sig_ts = getattr(signal, "timestamp", None)
        if isinstance(sig_ts, datetime):
            stamp = str(sig_ts.timestamp())
        signal_id = f"{strategy}_{stamp}"
    symbol = getattr(position, "symbol", None) or getattr(signal, "symbol", "") or ""
    return {
        "ts": utc_now_iso(ts),
        "event": "fill",
        "strategy": strategy,
        "symbol": str(symbol),
        "side": _direction_to_side(getattr(signal, "direction", None)),
        "lots": _num(getattr(position, "volume", None)),
        "entry": _num(getattr(position, "entry_price", None)),
        "exit": None,
        "pnl_usd": None,
        "balance_after": None,  # engine does not track demo account balance
        "position_id": (str(getattr(position, "position_id", "")) or None)
        if position is not None
        else None,
        "signal_id": signal_id,
    }


def trade_close_event(
    position: Any, strategy: Optional[str] = None, now: Optional[datetime] = None
) -> dict[str, Any]:
    """Build a frozen-schema ``close`` row from a closed position object."""
    ts = _event_ts(getattr(position, "closed_at", None), now)
    return {
        "ts": utc_now_iso(ts),
        "event": "close",
        "strategy": strategy or "",
        "symbol": str(getattr(position, "symbol", "") or ""),
        "side": _direction_to_side(getattr(position, "direction", None)),
        "lots": _num(getattr(position, "volume", None)),
        "entry": _num(getattr(position, "entry_price", None)),
        "exit": _num(getattr(position, "closed_price", None)),
        "pnl_usd": _num(getattr(position, "closed_pnl", None)),
        "balance_after": None,  # engine does not track demo account balance
        "position_id": str(getattr(position, "position_id", "") or "") or None,
        "signal_id": None,
    }


class DemoTradeLog:
    """Append-only frozen-schema trades.jsonl writer (thread-safe)."""

    def __init__(self, path: str):
        self.path = str(path)
        self._lock = threading.Lock()

    def append(self, row: dict[str, Any]) -> None:
        with self._lock:
            append_jsonl(self.path, row)


class DemoRuntime:
    """Engine-side bundle: trade log + demotion judge.

    The engine holds at most one of these (``engine._demo_judge``); every
    engine hook wraps its calls in try/except, so nothing here may raise.
    """

    def __init__(self, cfg: dict[str, Any]):
        self.cfg = cfg
        self.heartbeat_path = str(cfg["heartbeat_path"])
        self.trade_log = DemoTradeLog(str(cfg["trades_path"]))
        self.judge = DemoJudge(cfg)
        self._disabled: frozenset[str] = frozenset()

    def on_fill(self, result: Any, now: Optional[datetime] = None) -> None:
        event = trade_fill_event(result, now=now)
        self.trade_log.append(event)
        self.judge.on_fill(event)

    def on_close(
        self, position: Any, strategy: Optional[str] = None, now: Optional[datetime] = None
    ) -> None:
        event = trade_close_event(position, strategy=strategy, now=now)
        self.trade_log.append(event)
        self.judge.on_close(event)

    def on_bar_close(self, now: Optional[datetime] = None) -> None:
        """Evaluate rules + refresh the disabled cache at each bar close."""
        self._disabled = self.judge.sync_disabled(now)

    def is_disabled(self, candidate_id: str) -> bool:
        return candidate_id in self._disabled


def init_demo_runtime(cfg: dict[str, Any]) -> DemoRuntime:
    """Build the engine-side runtime from a loaded config. Never raises for
    environmental reasons beyond config errors (engine wraps the call)."""
    return DemoRuntime(cfg)


def atomic_write_json(path: str, payload: Any) -> None:
    """Atomic JSON write: tmp file + fsync + os.replace, parent dirs created."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=str(target.parent), prefix=f".{target.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, default=str)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, str(target))
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def load_profiles(profile_paths: list[str]) -> dict[str, dict[str, Any]]:
    """candidate_id → backtest profile row from run_summary.json files.

    Files are per-sprint ``data/bqes2/<sprint>/run_summary.json`` dicts with a
    ``candidates`` list (plain lists also accepted). Missing files are skipped
    — R3 then cannot fire for unprofiled candidates (documented fallback).
    """
    profiles: dict[str, dict[str, Any]] = {}
    for path in profile_paths:
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError):
            continue
        rows = data if isinstance(data, list) else data.get("candidates", [])
        for row in rows:
            cid = str(row.get("candidate_id", "") or "")
            if cid:
                profiles[cid] = row
    return profiles


STATE_ENTRY_KEYS = [
    "enabled",
    "realized_usd",
    "closed_trades",
    "wins",
    "hwm_usd",
    "dd_pct",
    "consec_losing_days",
    "disabled_by",
    "disabled_at",
]
RECEIPT_KEYS = ["ts", "rule", "strategy", "evidence", "action"]


class DemoJudge:
    """Mechanical demotion judge — rules R1-R5 over per-strategy realized PnL.

    State lives in the frozen-schema ``data/demo_judge/state.json``; every
    disable writes an append-only receipt to ``receipts.jsonl`` and the
    candidate_id to ``disable.json`` (atomic list rewrite). The engine skips
    disabled candidates at each bar close without a restart. Re-enable is a
    human/orchestrator action (see docs/edges/demo-judging-rules.md).

    Day semantics (UTC): a "losing day" has ≥1 closed trade and net pnl < 0;
    a day with no closed trades is skipped (does not break an R1 streak).
    R1 enforces on the *effective* streak — finalized losing days plus the
    in-progress day when it is already net-negative — so the 5th losing day
    demotes as soon as its close lands instead of a day later.
    """

    def __init__(self, cfg: dict[str, Any], now: Optional[Any] = None, read_only: bool = False):
        self.cfg = cfg
        self.baseline = float(cfg.get("baseline_usd", DEFAULTS["baseline_usd"]))
        self.rules = dict(cfg.get("rules", DEFAULTS["rules"]))
        self.state_path = str(cfg["state_path"])
        self.receipts_path = str(cfg["receipts_path"])
        self.disable_path = str(cfg["disable_path"])
        self.meta_path = str(cfg.get("meta_path", DEFAULTS["meta_path"]))
        self._now_fn = now or (lambda: datetime.now(timezone.utc))
        self._read_only = read_only
        self._lock = threading.RLock()
        # Read-only mode (CLI re-derivation): fresh in-memory state derived
        # purely from the supplied events — never loads or writes files.
        self.state = (
            {"updated_at": None, "baseline_usd": self.baseline, "strategies": {}}
            if read_only
            else self._load_state()
        )
        self.meta = {} if read_only else self._load_meta()
        self.profiles = load_profiles(list(cfg.get("profiles", [])))
        # Active-day ledgers (in-memory; today's closes are replayed from
        # trades.jsonl on init so an engine restart mid-day keeps R5 honest).
        self._strategy_day: dict[str, dict[str, Any]] = {}
        self._account_day: dict[str, Any] = {"date": None, "pnl": 0.0}
        self._open_positions: dict[str, str] = {}
        if not read_only:
            self._replay_today()

    # ── persistence ──────────────────────────────────────────────────

    def _now(self) -> datetime:
        return self._now_fn()

    def _fresh_entry(self) -> dict[str, Any]:
        # Key order mirrors the frozen schema contract exactly.
        return {
            "enabled": True,
            "realized_usd": 0.0,
            "closed_trades": 0,
            "wins": 0,
            "hwm_usd": self.baseline,
            "dd_pct": 0.0,
            "consec_losing_days": 0,
            "disabled_by": None,
            "disabled_at": None,
        }

    def _load_state(self) -> dict[str, Any]:
        try:
            with open(self.state_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError):
            data = None
        strategies = {}
        if isinstance(data, dict):
            for cid, entry in (data.get("strategies") or {}).items():
                merged = self._fresh_entry()
                if isinstance(entry, dict):
                    merged.update({k: entry[k] for k in entry if k in STATE_ENTRY_KEYS})
                strategies[str(cid)] = merged
        return {"updated_at": None, "baseline_usd": self.baseline, "strategies": strategies}

    def _save_state(self) -> None:
        if self._read_only:
            return
        self.state["updated_at"] = utc_now_iso(self._now())
        self.state["baseline_usd"] = self.baseline
        atomic_write_json(self.state_path, self.state)

    def _load_meta(self) -> dict[str, Any]:
        try:
            with open(self.meta_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError):
            data = {}
        return data if isinstance(data, dict) else {}

    def _save_meta(self) -> None:
        if self._read_only:
            return
        atomic_write_json(self.meta_path, self.meta)

    def _ensure(self, candidate_id: str) -> dict[str, Any]:
        entry = self.state["strategies"].get(candidate_id)
        if entry is None:
            entry = self._fresh_entry()
            self.state["strategies"][candidate_id] = entry
            self.meta.setdefault(
                candidate_id, {"first_seen_utc": utc_now_iso(self._now()), "r4_flagged_at": None}
            )
            self._save_meta()
        return entry

    # ── day ledgers ──────────────────────────────────────────────────

    @staticmethod
    def _day_of(ts: str) -> str:
        try:
            return datetime.fromisoformat(ts).astimezone(timezone.utc).strftime("%Y-%m-%d")
        except (ValueError, TypeError):
            return ""

    @staticmethod
    def _ts_of(event: dict[str, Any]) -> Optional[datetime]:
        """Event ``ts`` as a tz-aware UTC datetime, or None if unparseable."""
        try:
            ts = datetime.fromisoformat(str(event.get("ts", "") or ""))
        except (ValueError, TypeError):
            return None
        return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)

    def _finalize_strategy_day(self, candidate_id: str, today: str) -> None:
        ledger = self._strategy_day.get(candidate_id)
        if ledger is None or ledger["date"] == today:
            return
        entry = self._ensure(candidate_id)
        if ledger["pnl"] < 0:
            entry["consec_losing_days"] = int(entry["consec_losing_days"]) + 1
        else:
            entry["consec_losing_days"] = 0
        del self._strategy_day[candidate_id]

    def effective_consec(self, candidate_id: str, today: Optional[str] = None) -> int:
        """Finalized losing-day streak plus the in-progress UTC day when it is
        already net-negative. This is what R1 enforces on, so the 5th losing
        day demotes as soon as its close lands instead of a day later."""
        entry = self.state["strategies"].get(candidate_id)
        if entry is None:
            return 0
        today = today or self._now().astimezone(timezone.utc).strftime("%Y-%m-%d")
        total = int(entry["consec_losing_days"])
        ledger = self._strategy_day.get(candidate_id)
        if ledger is not None and ledger["date"] == today and ledger["pnl"] < 0:
            total += 1
        return total

    def _replay_today(self) -> None:
        """Rebuild today's day ledgers from trades.jsonl closes (state counters
        already include them; this only restores the in-memory day view)."""
        today = self._now().astimezone(timezone.utc).strftime("%Y-%m-%d")
        trades_path = str(self.cfg.get("trades_path", ""))
        if not trades_path:
            return
        try:
            with open(trades_path, "r", encoding="utf-8") as f:
                for line in f:
                    try:
                        row = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if row.get("event") != "close" or self._day_of(row.get("ts", "")) != today:
                        continue
                    cid = str(row.get("strategy", "") or "")
                    if not cid:
                        continue
                    pnl = float(row.get("pnl_usd") or 0.0)
                    self._strategy_day[cid] = {
                        "date": today,
                        "pnl": self._strategy_day.get(cid, {"pnl": 0.0})["pnl"] + pnl,
                    }
                    self._account_day = {"date": today, "pnl": self._account_day["pnl"] + pnl}
        except OSError:
            return

    # ── trade ingestion ──────────────────────────────────────────────

    def on_fill(self, event: dict[str, Any]) -> None:
        cid = str(event.get("strategy", "") or "")
        if not cid:
            return
        with self._lock:
            self._ensure(cid)
            pos_id = event.get("position_id")
            if pos_id:
                self._open_positions[str(pos_id)] = cid

    def on_close(self, event: dict[str, Any]) -> list[dict[str, Any]]:
        cid = str(event.get("strategy", "") or "")
        if not cid:
            return []
        now = self._now()
        # Day bucketing AND rule evaluation use the EVENT ts (position close
        # time), not the processing clock: re-derivation from trades.jsonl
        # (CLI, m3) must land trades — and finalize their day ledgers — in the
        # same UTC day the engine judged them in. Evaluating the close against
        # the wall/as-of clock instead finalized the just-created event-day
        # ledger as a NEW losing day on every replayed prior-day close (+1 R1
        # per close) and double-counted midnight-backlog closes in the engine.
        event_ts = self._ts_of(event) or now
        today = event_ts.astimezone(timezone.utc).strftime("%Y-%m-%d")
        with self._lock:
            entry = self._ensure(cid)
            pnl = float(event.get("pnl_usd") or 0.0)
            self._finalize_strategy_day(cid, today)
            ledger = self._strategy_day.get(cid)
            if ledger is None or ledger["date"] != today:
                ledger = {"date": today, "pnl": 0.0}
                self._strategy_day[cid] = ledger
            ledger["pnl"] += pnl
            if self._account_day["date"] != today:
                self._account_day = {"date": today, "pnl": 0.0}
            self._account_day["pnl"] += pnl

            entry["realized_usd"] = float(entry["realized_usd"]) + pnl
            entry["closed_trades"] = int(entry["closed_trades"]) + 1
            if pnl > 0:
                entry["wins"] = int(entry["wins"]) + 1
            equity = self.baseline + float(entry["realized_usd"])
            if equity > float(entry["hwm_usd"]):
                entry["hwm_usd"] = equity
            dd_usd = float(entry["hwm_usd"]) - equity
            entry["dd_pct"] = (dd_usd / self.baseline) * 100.0
            self._save_state()
            pos_id = event.get("position_id")
            if pos_id:
                self._open_positions.pop(str(pos_id), None)
            return self.evaluate(event_ts)

    # ── rules ────────────────────────────────────────────────────────

    def _receipt(self, rule: str, cid: str, evidence: dict[str, Any], action: str) -> dict[str, Any]:
        return {
            "ts": utc_now_iso(self._now()),
            "rule": rule,
            "strategy": cid,
            "evidence": evidence,
            "action": action,
        }

    def _disable(
        self,
        candidate_id: str,
        rule: str,
        evidence: dict[str, Any],
        now: datetime,
        receipts: list[dict[str, Any]],
    ) -> None:
        entry = self.state["strategies"][candidate_id]
        entry["enabled"] = False
        entry["disabled_by"] = rule
        entry["disabled_at"] = utc_now_iso(now)
        receipt = self._receipt(rule, candidate_id, evidence, "disabled")
        receipts.append(receipt)

    def _write_receipts_and_disable_list(self, receipts: list[dict[str, Any]]) -> None:
        if self._read_only:
            return
        for receipt in receipts:
            append_jsonl(self.receipts_path, receipt)
        if receipts:
            disabled_ids = sorted(
                cid for cid, e in self.state["strategies"].items() if not e["enabled"]
            )
            atomic_write_json(self.disable_path, disabled_ids)

    def evaluate(self, now: Optional[datetime] = None) -> list[dict[str, Any]]:
        """Run R1-R5 over current state; write receipts + disable.json for any
        new enforcement. Idempotent per trigger (disabled entries are never
        re-evaluated until a human re-enables them)."""
        now = now or self._now()
        today = now.astimezone(timezone.utc).strftime("%Y-%m-%d")
        receipts: list[dict[str, Any]] = []
        with self._lock:
            r1_max = int(self.rules.get("r1_consec_losing_days", 5))
            r2_pct = float(self.rules.get("r2_strategy_dd_pct", 6.0))
            r3_min = int(self.rules.get("r3_min_closed_trades", 30))
            r3_buf = float(self.rules.get("r3_win_rate_buffer", 0.15))
            r4_days = int(self.rules.get("r4_flag_days", 30))
            r5_pct = float(self.rules.get("r5_account_daily_loss_pct", 2.5))

            for cid in list(self.state["strategies"].keys()):
                entry = self.state["strategies"][cid]
                if entry["enabled"]:
                    self._finalize_strategy_day(cid, today)

            # R4 zero-sample: flag once, never auto-disable.
            for cid, entry in self.state["strategies"].items():
                if not entry["enabled"] or int(entry["closed_trades"]) != 0:
                    continue
                meta = self.meta.get(cid) or {}
                first_seen = meta.get("first_seen_utc")
                if not first_seen:
                    continue
                try:
                    age_days = (now - datetime.fromisoformat(first_seen)).total_seconds() / 86400.0
                except ValueError:
                    continue
                if age_days >= r4_days and not meta.get("r4_flagged_at"):
                    meta = self.meta.setdefault(
                        cid, {"first_seen_utc": first_seen, "r4_flagged_at": None}
                    )
                    receipts.append(
                        self._receipt(
                            "R4",
                            cid,
                            {
                                "first_seen_utc": first_seen,
                                "days_since_enablement": round(age_days, 2),
                                "closed_trades": 0,
                                "threshold_days": r4_days,
                            },
                            "flagged",
                        )
                    )
                    self.meta[cid]["r4_flagged_at"] = utc_now_iso(now)
                    self._save_meta()

            for cid, entry in self.state["strategies"].items():
                if not entry["enabled"]:
                    continue  # latched: re-enable is a human action
                closed = int(entry["closed_trades"])
                # R1 consecutive losing UTC days (finalized streak + the
                # in-progress day when already net-negative)
                consec = self.effective_consec(cid, today)
                if consec >= r1_max:
                    self._disable(
                        cid,
                        "R1",
                        {"consec_losing_days": consec, "threshold_days": r1_max},
                        now,
                        receipts,
                    )
                    continue
                # R2 per-strategy drawdown from HWM, pct of baseline
                if float(entry["dd_pct"]) >= r2_pct:
                    self._disable(
                        cid,
                        "R2",
                        {
                            "dd_pct": round(float(entry["dd_pct"]), 4),
                            "threshold_pct": r2_pct,
                            "hwm_usd": float(entry["hwm_usd"]),
                            "realized_usd": float(entry["realized_usd"]),
                            "baseline_usd": self.baseline,
                        },
                        now,
                        receipts,
                    )
                    continue
                # R3 live/backtest win-rate divergence
                profile = self.profiles.get(cid)
                if closed >= r3_min and profile is not None:
                    live_wr = float(entry["wins"]) / closed
                    backtest_wr = float(profile.get("mean_win_rate", 0.0) or 0.0)
                    if live_wr < backtest_wr - r3_buf:
                        self._disable(
                            cid,
                            "R3",
                            {
                                "closed_trades": closed,
                                "live_win_rate": round(live_wr, 4),
                                "backtest_mean_win_rate": round(backtest_wr, 4),
                                "buffer": r3_buf,
                            },
                            now,
                            receipts,
                        )
                        continue

            # R5 account circuit: disable ALL enabled strategies.
            if self._account_day["date"] == today:
                threshold_usd = -self.baseline * (r5_pct / 100.0)
                if self._account_day["pnl"] <= threshold_usd:
                    enabled_ids = [
                        cid for cid, e in self.state["strategies"].items() if e["enabled"]
                    ]
                    for cid in enabled_ids:
                        self._disable(
                            cid,
                            "R5",
                            {
                                "account_day_pnl_usd": round(self._account_day["pnl"], 2),
                                "threshold_usd": round(threshold_usd, 2),
                                "baseline_usd": self.baseline,
                            },
                            now,
                            receipts,
                        )
                    receipts.append(
                        self._receipt(
                            "R5",
                            "ALL",
                            {
                                "account_day_pnl_usd": round(self._account_day["pnl"], 2),
                                "threshold_usd": round(threshold_usd, 2),
                                "disabled": enabled_ids,
                            },
                            "disabled",
                        )
                    )

            self._write_receipts_and_disable_list(receipts)
        return receipts

    def sync_disabled(self, now: Optional[datetime] = None) -> frozenset[str]:
        """Evaluate rules, then merge judge-latched and externally-written
        disable.json ids (a human may disable a candidate by hand)."""
        self.evaluate(now)
        disabled: set[str] = {
            cid for cid, e in self.state["strategies"].items() if not e["enabled"]
        }
        try:
            with open(self.disable_path, "r", encoding="utf-8") as f:
                external = json.load(f)
            if isinstance(external, list):
                disabled.update(str(cid) for cid in external)
        except (OSError, json.JSONDecodeError):
            pass
        return frozenset(disabled)

    @property
    def account_day(self) -> dict[str, Any]:
        """Current (or latest replayed) UTC account-day ledger view."""
        return dict(self._account_day)


def derive_state(
    events: list[dict[str, Any]],
    cfg: dict[str, Any],
    now: datetime,
) -> DemoJudge:
    """Re-derive judge state from frozen-schema trades.jsonl events — READ-ONLY.

    Feeds the events through a read-only DemoJudge (no file loads, no file
    writes) and returns the judge whose in-memory state carries the derived
    per-strategy entries, disables, receipts decisions, and day ledgers as of
    ``now``. Used by scripts/demo_judge.py; never touches engine state files.
    """
    judge = DemoJudge(cfg, now=lambda: now, read_only=True)
    for event in events:
        etype = event.get("event")
        if etype == "fill":
            judge.on_fill(event)
        elif etype == "close":
            judge.on_close(event)
    judge.evaluate(now)
    return judge
