"""Screening gate — single source of truth (card 7dad0e05, spec §10-R3).

Pins the standing RSI/quant screening bar so every cycle, desk run, and
review reads the SAME thresholds from THIS module (never re-derived inline):

  * COSTED      — every reported trade must carry broker-scaled costs
                  (tournament.harness.cost_model_for); gross results are
                  NEVER reportable as costed. Ties debt card 61f956c5
                  (F-mvf20-001 gross-as-costed miss).
  * BOTH-HALVES — the evaluation window is split in half; the edge must
                  hold in BOTH halves (split-stability discipline).
  * >=20 TPM    — at least 20 trades per month across the window.

HARD-FAIL: if cost_model_for(symbol) returns None (no cost model for the
symbol) the gate raises ScreeningGateHardFail immediately. A hypothesis
without a cost model cannot be tested, and a gross backtest can never be
passed off as costed.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Optional, Sequence

GATE_NAME = "ayumi_screening_gate_v1"

MIN_TRADES_PER_MONTH = 20
"""Standing bar (spec §4-A3): costed, both halves, >=20 trades per month."""

COSTED_REQUIRED = True
BOTH_HALVES_REQUIRED = True


class ScreeningGateHardFail(Exception):
    """Raised when evaluation cannot proceed honestly (e.g. no cost model)."""


@dataclass(frozen=True)
class GateVerdict:
    """Result of applying the pinned screening bar to one evaluation."""

    passed: bool
    gate: str = GATE_NAME
    checks: dict = field(default_factory=dict)
    reasons: list = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "gate": self.gate,
            "passed": self.passed,
            "checks": self.checks,
            "reasons": self.reasons,
        }


def cost_model_for(symbol: str) -> Optional[dict]:
    """Resolve the pinned cost model for a symbol.

    Delegates to tournament.harness.cost_model_for (FTMO cost table), the
    existing single implementation. Returns None when no model exists for
    the symbol — callers MUST treat None as a hard stop, never as
    "zero costs".
    """
    try:
        import sys

        repo_root = __file__.rsplit("/src/forex_bot/", 1)[0] + "/src/forex_bot"
        if repo_root not in sys.path:
            sys.path.insert(0, repo_root)
        from tournament.harness import cost_model_for as _cmf  # noqa: PLC0415
    except Exception:
        # Tournament harness unavailable (e.g. unit tests): no model is
        # resolvable, which by this module's contract is a hard fail for
        # any real evaluation.
        return None
    return _cmf(symbol)


def require_cost_model(symbol: str, resolved: Optional[Any] = None) -> Any:
    """HARD-FAIL unless a cost model exists for `symbol`.

    Pass `resolved` to inject an already-resolved model (dependency
    injection for tests); otherwise resolves via cost_model_for().
    """
    model = resolved if resolved is not None else cost_model_for(symbol)
    if model is None:
        raise ScreeningGateHardFail(
            f"no cost model for symbol {symbol!r}: hypothesis is UNTESTABLE "
            "under the pinned gate; gross results are not admissible "
            "(debt 61f956c5)"
        )
    return model


def split_halves(trades: Sequence[Mapping[str, Any]]) -> tuple[list, list]:
    """Split trades into first/second half by entry order (chronological)."""
    n = len(trades)
    mid = n // 2
    return list(trades[:mid]), list(trades[mid:])


def _edge_positive(trades: Sequence[Mapping[str, Any]]) -> bool:
    """Edge = positive mean costed pnl_per_r across the given trades."""
    vals = [float(t.get("pnl", t.get("pnl_per_r", 0.0))) for t in trades]
    if not vals:
        return False
    return (sum(vals) / len(vals)) > 0.0


def trades_per_month(
    trades: Sequence[Mapping[str, Any]], window_start: str, window_end: str
) -> float:
    """Trades per month over the evaluation window (calendar months)."""
    from datetime import date

    d0 = date.fromisoformat(window_start[:10])
    d1 = date.fromisoformat(window_end[:10])
    months = max((d1.year - d0.year) * 12 + (d1.month - d0.month) + (1 if d1.day > d0.day else 0), 1)
    return len(trades) / months


def evaluate(
    *,
    symbol: str,
    trades: Sequence[Mapping[str, Any]],
    window_start: str,
    window_end: str,
    cost_model: Optional[Any] = None,
    min_tpm: int = MIN_TRADES_PER_MONTH,
) -> GateVerdict:
    """Apply the pinned gate: costed + both-halves + >=min_tpm.

    RW-2: there is NO caller-supplied `costed` flag. Costing is derived
    STRICTLY from the trades themselves (every trade must carry its
    cost_modeled marker); a caller asserting 'costed' for gross trades is
    exactly the F-mvf20-001 class and cannot pass.

    HARD-FAILS (raises ScreeningGateHardFail) when cost_model_for(symbol)
    is None — before any pass/fail reading is produced.
    """
    require_cost_model(symbol, resolved=cost_model)

    reasons: list[str] = []
    checks: dict[str, Any] = {}

    # Costing is read off the trades, never trusted from the caller.
    is_costed = (
        bool(trades)
        and all(bool(t.get("cost_modeled")) for t in trades)
    )
    checks["costed"] = is_costed
    if COSTED_REQUIRED and not is_costed:
        reasons.append("results are not fully cost-modeled; gross is not reportable as costed")

    if len(trades) < 2:
        first_half_ok = second_half_ok = False
    else:
        first, second = split_halves(trades)
        first_half_ok = _edge_positive(first)
        second_half_ok = _edge_positive(second)
    checks["first_half_positive"] = first_half_ok
    checks["second_half_positive"] = second_half_ok
    if BOTH_HALVES_REQUIRED and not (first_half_ok and second_half_ok):
        reasons.append("edge does not hold in both window halves (split-stability)")

    tpm = trades_per_month(trades, window_start, window_end)
    checks["trades_per_month"] = round(tpm, 2)
    checks["min_trades_per_month"] = min_tpm
    if tpm < min_tpm:
        reasons.append(f"trades/month {tpm:.2f} below pinned floor {min_tpm}")

    return GateVerdict(passed=not reasons, checks=checks, reasons=reasons)
