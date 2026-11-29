"""Qualifier auto-join to the demo roster (card 09c2f876).

When a candidate passes the FTMO paper gate in the hopper pipeline, it is
AUTOMATICALLY added to ``config/engines/slot-a/demo-roster.yaml``
(``enabled: true``), with ``auto_enable_cap`` raised accordingly — subject
to guard rails (owner approval 2026-11-19T22:04Z):

  G1  duplicate ``candidate_id`` in the roster → REFUSE (attribution safety)
  G2  roster soft cap: enabled count >= ``soft_cap`` (default 20) → REFUSE
  G3  family dedup: >= ``max_per_family_symbol`` (default 2) enabled entries
      with the same (family, symbol) → REFUSE
  G4  symbol/margin overlap sanity: >= ``max_concurrent_per_symbol``
      (default 4) enabled entries on the same symbol → REFUSE
  G5  candidate sanity: known family, whitelisted tf (engine whitelist
      M5/M15/M60/H4), required params present → REFUSE otherwise (fail
      closed exactly like the roster runner does)

Every join AND every refusal appends an audit line (HR43 append-safe,
count-verified) to ``data/hopper/autojoin_ledger.jsonl`` with timestamp +
source batch.

DEPLOY STAYS AVA-GATED: auto-join writes the config + notification only.
Automated restart of the roster unit is available only behind the config
flag ``autojoin.auto_deploy`` (DEFAULT OFF) — with the default, nothing is
restarted and the join surfaces in the hopper receipt/log for Ava.
"""

from __future__ import annotations

import datetime as dt
import fcntl
import json
import os
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

_REPO_ROOT = Path(__file__).resolve().parents[3]
ROSTER_PATH = _REPO_ROOT / "config" / "engines" / "slot-a" / "demo-roster.yaml"
LEDGER_PATH = _REPO_ROOT / "data" / "hopper" / "autojoin_ledger.jsonl"

#: Roster soft cap (card spec default 20; owner-adjustable via roster
#: ``autojoin.soft_cap``).
DEFAULT_SOFT_CAP = 20
#: Max enabled strategies per (family, symbol) — family dedup.
DEFAULT_MAX_PER_FAMILY_SYMBOL = 2
#: Max enabled strategies per symbol (margin/concurrent-position sanity).
DEFAULT_MAX_CONCURRENT_PER_SYMBOL = 4

#: Engine whitelist (ForwardTestEngine._ALLOWED_TIMEFRAMES, minutes).
ENGINE_TF_MINUTES = {5, 15, 60, 240}


def compatible_tf_minutes(roster: dict) -> set[int]:
    """tfs the CURRENT roster runner accepts for this roster config (R2).

    Mirrors run_wave5_paper_demo._build_strategies_roster: the entry tf must
    be engine-whitelisted AND bar-period compatible — entry == base bar
    period, or both in (5, 15). With this roster's bar_period_minutes: 5
    that is exactly {5, 15} (M60/M240 qualifiers are NOT joinable yet —
    they would _fatal the roster at boot).
    """
    try:
        bar = int(roster.get("bar_period_minutes", 5))
    except (TypeError, ValueError):
        bar = 5
    return {m for m in ENGINE_TF_MINUTES
            if m == bar or (bar in (5, 15) and m in (5, 15))}

#: candidate-id/family slug → roster family name (the runner accepts both).
FAMILY_BY_SLUG = {
    "kz-adx": "killzone_adx_grid_v5",
    "killzone_adx_grid_v5": "killzone_adx_grid_v5",
    "dc-rsi": "donchian_rsi_grid_v5",
    "donchian_rsi_grid_v5": "donchian_rsi_grid_v5",
    "dc-rsi-htf": "donchian_rsi_htf_grid_v7",
    "donchian_rsi_htf_grid_v7": "donchian_rsi_htf_grid_v7",
}

#: Required params per roster family (mirrors the roster runner's fail-closed
#: param checks — a join that the runner would reject at boot must not land).
REQUIRED_PARAMS = {
    "killzone_adx_grid_v5": [("adx_threshold", float)],
    "donchian_rsi_grid_v5": [("donchian_period", int)],
    "donchian_rsi_htf_grid_v7": [("donchian_period", int), ("htf_ema_period", int)],
}


class AutoJoinRefusal(Exception):
    """A guard rail refused the join; carries a stable reason code."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(f"{reason}: {detail}")
        self.reason = reason
        self.detail = detail


@dataclass
class AutoJoinDecision:
    candidate_id: str
    joined: bool
    reason: str            # "joined" | refusal reason code | "error"
    detail: str
    family: str | None = None
    symbol: str | None = None
    tf: str | None = None


@dataclass
class AutoJoinSummary:
    source_batch: str
    decisions: list[AutoJoinDecision] = field(default_factory=list)
    roster_changed: bool = False
    auto_enable_cap: int | None = None
    auto_deploy: bool = False   # always False unless config flag flips it on
    deployed: bool = False

    def to_dict(self) -> dict:
        return {
            "source_batch": self.source_batch,
            "roster_changed": self.roster_changed,
            "auto_enable_cap": self.auto_enable_cap,
            "auto_deploy": self.auto_deploy,
            "deployed": self.deployed,
            "joined": [d.candidate_id for d in self.decisions if d.joined],
            "refused": [
                {"candidate_id": d.candidate_id, "reason": d.reason, "detail": d.detail}
                for d in self.decisions if not d.joined
            ],
        }


def _utcnow() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def read_autojoin_settings(roster: dict) -> dict:
    """Read the optional ``autojoin:`` block (all defaults card-specified)."""
    block = roster.get("autojoin") or {}
    if not isinstance(block, dict):
        block = {}
    try:
        soft_cap = int(block.get("soft_cap", DEFAULT_SOFT_CAP))
    except (TypeError, ValueError):
        soft_cap = DEFAULT_SOFT_CAP
    try:
        max_family = int(block.get("max_per_family_symbol", DEFAULT_MAX_PER_FAMILY_SYMBOL))
    except (TypeError, ValueError):
        max_family = DEFAULT_MAX_PER_FAMILY_SYMBOL
    try:
        max_symbol = int(block.get("max_concurrent_per_symbol", DEFAULT_MAX_CONCURRENT_PER_SYMBOL))
    except (TypeError, ValueError):
        max_symbol = DEFAULT_MAX_CONCURRENT_PER_SYMBOL
    return {
        "soft_cap": max(soft_cap, 1),
        "max_per_family_symbol": max(max_family, 1),
        "max_concurrent_per_symbol": max(max_symbol, 1),
        # DEPLOY GATE: automated restart stays OFF unless explicitly enabled.
        "auto_deploy": bool(block.get("auto_deploy", False)),
    }


def candidate_to_roster_entry(cand: dict, *,
                              allowed_tf_minutes: set[int] | None = None) -> dict:
    """Build a demo_roster_v1 strategy entry from a fanout candidate artifact.

    Fails closed (AutoJoinRefusal) on anything the roster runner would
    reject at boot: unknown family, non-whitelisted or bar-period-
    incompatible tf (``tf_not_joinable`` — engine-compatible only, R2),
    missing/mistyped params. tf is always emitted in the runner's expected
    M-format (never 'H4').
    """
    cid = str(cand.get("candidate_id") or "")
    if not cid:
        raise AutoJoinRefusal("candidate_sanity", "candidate artifact has no candidate_id")
    family_slug = str(cand.get("family") or cand.get("family_slug") or "")
    family = FAMILY_BY_SLUG.get(family_slug) or FAMILY_BY_SLUG.get(family_slug.lower())
    if family is None:
        raise AutoJoinRefusal("candidate_sanity", f"unknown family {family_slug!r} for {cid}")
    symbol = str(cand.get("symbol") or "").upper()
    if not symbol:
        raise AutoJoinRefusal("candidate_sanity", f"candidate {cid} has no symbol")
    tf_raw = str(cand.get("timeframe") or cand.get("tf") or "").upper()
    tf_minutes = int(tf_raw[1:]) if tf_raw.startswith("M") and tf_raw[1:].isdigit() else None
    allowed = allowed_tf_minutes if allowed_tf_minutes is not None else {5, 15}
    if tf_minutes is None or tf_minutes not in ENGINE_TF_MINUTES:
        raise AutoJoinRefusal(
            "candidate_sanity", f"candidate {cid}: tf {tf_raw!r} not engine-whitelisted "
            f"{sorted(ENGINE_TF_MINUTES)} (M-format minutes)")
    if tf_minutes not in allowed:
        raise AutoJoinRefusal(
            "tf_not_joinable", f"candidate {cid}: tf M{tf_minutes} is engine-whitelisted "
            f"but not bar-period compatible for this roster (joinable: "
            f"{sorted('M' + str(m) for m in allowed)}) — not joinable yet")
    tf = f"M{tf_minutes}"
    params = cand.get("params") or {}
    if not isinstance(params, dict):
        raise AutoJoinRefusal("candidate_sanity", f"candidate {cid}: params not a mapping")
    for key, typ in REQUIRED_PARAMS[family]:
        try:
            typ(params[key])
        except (KeyError, TypeError, ValueError):
            raise AutoJoinRefusal(
                "candidate_sanity", f"candidate {cid}: family {family} requires "
                f"{typ.__name__} params.{key}, got {params!r}") from None
    return {
        "candidate_id": cid,
        "family": family,
        "symbol": symbol,
        "tf": tf,
        "params": dict(params),
        "enabled": True,
    }


def check_guard_rails(roster: dict, entry: dict, *, soft_cap: int = DEFAULT_SOFT_CAP,
                      max_per_family_symbol: int = DEFAULT_MAX_PER_FAMILY_SYMBOL,
                      max_concurrent_per_symbol: int = DEFAULT_MAX_CONCURRENT_PER_SYMBOL,
                      ) -> None:
    """Raise AutoJoinRefusal if any guard rail vetoes the join; else None.

    Order: duplicate id → soft cap → family dedup → symbol overlap. Pure —
    never mutates ``roster``.
    """
    strategies = roster.get("strategies") or []
    cid = entry["candidate_id"]
    existing_ids = {str(s.get("candidate_id")) for s in strategies}
    if cid in existing_ids:
        raise AutoJoinRefusal("duplicate_candidate_id", f"{cid} already on the roster")
    enabled = [s for s in strategies if s.get("enabled")]
    if len(enabled) >= soft_cap:
        raise AutoJoinRefusal(
            "roster_soft_cap", f"enabled roster entries {len(enabled)} >= soft cap {soft_cap}")
    family_symbol = sum(
        1 for s in enabled
        if str(s.get("family")) == entry["family"] and str(s.get("symbol")) == entry["symbol"])
    if family_symbol >= max_per_family_symbol:
        raise AutoJoinRefusal(
            "family_dedup", f"{family_symbol} enabled {entry['family']} entries on "
            f"{entry['symbol']} >= max {max_per_family_symbol} per family per symbol")
    per_symbol = sum(1 for s in enabled if str(s.get("symbol")) == entry["symbol"])
    if per_symbol >= max_concurrent_per_symbol:
        raise AutoJoinRefusal(
            "symbol_overlap", f"{per_symbol} enabled entries on {entry['symbol']} >= max "
            f"{max_concurrent_per_symbol} concurrent per symbol (margin sanity)")


def join_candidate(roster: dict, entry: dict, **caps: int) -> AutoJoinDecision:
    """Guard-rail-checked join against an in-memory roster. Pure.

    Returns the decision; on success the caller applies it via
    :func:`apply_decision` (kept separate so refusals never touch state).
    """
    try:
        check_guard_rails(roster, entry, **caps)
    except AutoJoinRefusal as exc:
        return AutoJoinDecision(entry["candidate_id"], False, exc.reason, exc.detail,
                                entry["family"], entry["symbol"], entry["tf"])
    return AutoJoinDecision(entry["candidate_id"], True, "joined",
                            "passed all guard rails", entry["family"], entry["symbol"],
                            entry["tf"])


def apply_decision(roster: dict, decision: AutoJoinDecision, entry: dict) -> None:
    """Mutate ``roster`` for a JOINED decision: append entry, raise the cap.

    ``auto_enable_cap`` rises by one per join but never above the soft cap
    (the cap semantics belong to the owner; auto-join only keeps pace with
    what it added).
    """
    roster.setdefault("strategies", []).append(dict(entry))
    try:
        cap = int(roster.get("auto_enable_cap", 0))
    except (TypeError, ValueError):
        cap = 0
    roster["auto_enable_cap"] = min(cap + 1, int(roster.get("autojoin", {})
                                                 .get("soft_cap", DEFAULT_SOFT_CAP)))


def append_ledger(lines: list[dict], ledger_path: Path = LEDGER_PATH) -> int:
    """HR43 append-safe audit: O_APPEND single-write lines, fsync, then
    count-verify against the file. Returns verified appended count."""
    if not lines:
        return 0
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    payload = "".join(json.dumps(ln, sort_keys=True) + "\n" for ln in lines)
    fd = os.open(str(ledger_path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    try:
        os.write(fd, payload.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    written = len(lines)
    with open(ledger_path, "rb") as fh:
        stored = sum(1 for ln in fh.read().splitlines() if ln.strip())
    if stored < written:
        raise OSError(f"autojoin ledger count-verify failed: {stored} lines < {written} written")
    return written


def load_roster(roster_path: Path = ROSTER_PATH) -> dict:
    cfg = yaml.safe_load(roster_path.read_text(encoding="utf-8")) or {}
    if cfg.get("schema") != "demo_roster_v1":
        raise AutoJoinRefusal("roster_invalid",
                              f"{roster_path}: schema must be demo_roster_v1, "
                              f"got {cfg.get('schema')!r}")
    return cfg


def read_header(roster_path: Path) -> str:
    """Verbatim leading comment/blank block of the roster yaml (R3).

    The live roster's header carries owner rulings (auto-enable-cap
    semantics, CB1 transport-seam cutover, host-pin AC5) — preserved
    verbatim across every autojoin write.
    """
    header: list[str] = []
    with open(roster_path, encoding="utf-8") as fh:
        for line in fh:
            if line.strip() == "" or line.lstrip().startswith("#"):
                header.append(line)
            else:
                break
    return "".join(header).rstrip("\n")


def write_roster(roster: dict, roster_path: Path = ROSTER_PATH) -> None:
    """Atomic config write under the roster flock."""
    with _roster_lock(roster_path):
        _write_roster_unlocked(roster, roster_path)


@contextmanager
def _roster_lock(roster_path: Path):
    """The roster critical-section lock (R4): readers AND writers of the
    read-modify-write cycle take this flock — so concurrent autojoin
    transactions compose instead of last-writer-wins losing joins."""
    roster_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = roster_path.with_suffix(".yaml.autojoin-lock")
    with open(lock_path, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _write_roster_unlocked(roster: dict, roster_path: Path) -> None:
    """Atomic config write — MUST be called with the roster lock held.
    Preserves key order AND the file's leading comment header verbatim (R3).
    """
    # header read under the lock so it reflects the last writer
    header = read_header(roster_path) if roster_path.exists() else ""
    prefix = f"{header}\n\n" if header else ""
    # unique tmp inside the lock: two writers never share a tmp file
    tmp = roster_path.with_name(
        roster_path.name + f".autojoin-tmp-{os.getpid()}-{time.time_ns()}")
    tmp.write_text(prefix + yaml.safe_dump(roster, sort_keys=False,
                                           default_flow_style=False),
                   encoding="utf-8")
    tmp.replace(roster_path)


def update_roster(roster_path: Path, mutate):
    """Locked read-modify-write transaction on the roster yaml.

    ``mutate(roster)`` runs under the flock (load → mutate → write), so two
    concurrent writers compose instead of last-writer-wins losing entries.
    """
    with _roster_lock(roster_path):
        roster = load_roster(roster_path)
        mutate(roster)
        _write_roster_unlocked(roster, roster_path)
        return roster


def autojoin_qualifiers(qualified: list[dict], *, source_batch: str,
                        roster_path: Path = ROSTER_PATH,
                        ledger_path: Path = LEDGER_PATH) -> AutoJoinSummary:
    """Auto-join FTMO paper-gate qualifiers to the demo roster.

    ``qualified`` is a list of fanout candidate artifacts (per-candidate
    ``candidates/<cid>.json``: candidate_id, family, symbol, timeframe,
    params). Every decision — join or refusal — is ledgered with timestamp +
    source batch. Config is written atomically only if at least one join
    succeeded. Deploy is NOT triggered here beyond recording the config
    flag state (``autojoin.auto_deploy``, default OFF → Ava-gated).
    The ENTIRE read-modify-write cycle (load → decide → apply → write)
    runs inside the roster flock (R4): concurrent joiners compose instead
    of last-writer-wins silently dropping joins (Rin r2 probe: 8-way
    lost 7 of 8).
    """
    with _roster_lock(roster_path):
        roster = load_roster(roster_path)
        settings = read_autojoin_settings(roster)
        allowed_tf = compatible_tf_minutes(roster)
        summary = AutoJoinSummary(source_batch=source_batch)
        summary.auto_deploy = settings["auto_deploy"]
        pending: list[tuple[AutoJoinDecision, dict | None]] = []
        for cand in qualified:
            try:
                entry = candidate_to_roster_entry(cand, allowed_tf_minutes=allowed_tf)
            except AutoJoinRefusal as exc:
                pending.append((AutoJoinDecision(str(cand.get("candidate_id") or "?"),
                                                 False, exc.reason, exc.detail), None))
                summary.decisions.append(pending[-1][0])
                continue
            # R1: guard rails run against the roster state INCLUDING joins
            # and refusals already decided in this batch — decisions are
            # applied (or not) IMMEDIATELY, so an in-batch duplicate id or a
            # batch that would exhaust family-dedup / symbol-cap / soft-cap
            # slots is refused here, never accumulated against the
            # pre-batch snapshot.
            decision = join_candidate(roster, entry,
                                      soft_cap=settings["soft_cap"],
                                      max_per_family_symbol=settings["max_per_family_symbol"],
                                      max_concurrent_per_symbol=settings["max_concurrent_per_symbol"])
            if decision.joined:
                apply_decision(roster, decision, entry)
            pending.append((decision, entry if decision.joined else None))
            summary.decisions.append(decision)
        joined = sum(1 for d, _ in pending if d.joined)
        if joined > 0:
            _write_roster_unlocked(roster, roster_path)  # lock already held
            summary.roster_changed = True
            summary.auto_enable_cap = int(roster.get("auto_enable_cap") or 0)
    stamp = _utcnow()
    ledger_lines = [
        {
            "schema": "autojoin_ledger_v1",
            "at": stamp,
            "source_batch": source_batch,
            "candidate_id": d.candidate_id,
            "decision": "joined" if d.joined else "refused",
            "reason": d.reason,
            "detail": d.detail,
            "family": d.family, "symbol": d.symbol, "tf": d.tf,
        }
        for d, _ in pending
    ]
    append_ledger(ledger_lines, ledger_path)
    return summary


def collect_candidate_artifacts(out_dir: Path, qualified_ids: list[str]) -> list[dict]:
    """Load fanout candidate artifacts for qualified ids from a wave out-dir.

    Missing/unreadable artifacts yield a candidate_sanity refusal entry so
    the id is still ledgered — never silently dropped.
    """
    artifacts: list[dict] = []
    cands_dir = out_dir / "candidates"
    for cid in qualified_ids:
        path = cands_dir / f"{cid}.json"
        try:
            art = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(art, dict):
                raise ValueError("artifact not a mapping")
            artifacts.append(art)
        except (OSError, json.JSONDecodeError, ValueError):
            artifacts.append({"candidate_id": cid})
    return artifacts
