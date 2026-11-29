"""GATE-2 acceptance checks (spec §9): unratified active version yields zero
passes, atomic swap keeps the old bar active until the new one is ratified, and
TTL / bar-expiry / evidence-staleness enforcement.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest
from cabal_gate.bar import BarRegistry, RatificationError, evaluate_evidence_against_bar
from cabal_gate.evidence import compile_evidence
from cabal_gate.types import (
    BarStatus,
    BlockReason,
    EvidenceWindow,
    Outcome,
    SignalRef,
    SignalStats,
)

from tests.unit.cabal_gate.conftest import make_bar, make_trade

UTC = timezone.utc
NOW = datetime(2026, 10, 19, 12, 0, tzinfo=UTC)
RATIFIED_AT = datetime(2026, 10, 2, tzinfo=UTC)


def _good_evidence(signal, holdout_window, ledger_trades, good_stats):
    return compile_evidence(signal, ledger_trades, good_stats, holdout_window)


def _ratified(bar, *, at=NOW):
    return replace(bar, status=BarStatus.ACTIVE, ratified_by="owner", ratified_at=at)


def _seeded(version="bar-1.0.0", *, min_win_rate=0.45, derived_window, temporal, at=RATIFIED_AT):
    """A ratified ACTIVE bar, built in one readable line."""
    bar = make_bar(
        version=version,
        min_win_rate=min_win_rate,
        derived_window=derived_window,
        temporal=temporal,
    )
    return _ratified(bar, at=at)


# ---------------------------------------------------------------------------
# Unratified -> zero passes
# ---------------------------------------------------------------------------


def test_no_bar_at_all_blocks(signal, holdout_window, ledger_trades, good_stats):
    evidence = _good_evidence(signal, holdout_window, ledger_trades, good_stats)
    decision = evaluate_evidence_against_bar(evidence, None, now=NOW)
    assert decision.outcome is Outcome.BLOCK
    assert decision.reason is BlockReason.BAR_UNRATIFIED


def test_pending_bar_blocks_even_with_excellent_evidence(
    signal, holdout_window, ledger_trades, good_stats, derived_window, bound_temporal
):
    pending = make_bar(
        min_win_rate=0.10, derived_window=derived_window, temporal=bound_temporal
    )
    assert pending.is_ratified is False

    registry = BarRegistry([pending])
    assert registry.active_bar() is None

    evidence = _good_evidence(signal, holdout_window, ledger_trades, good_stats)
    decision = evaluate_evidence_against_bar(evidence, registry.active_bar(), now=NOW)
    assert decision.outcome is Outcome.BLOCK
    assert decision.reason is BlockReason.BAR_UNRATIFIED


def test_active_but_unratified_bar_blocks(
    signal, holdout_window, ledger_trades, good_stats, derived_window, bound_temporal
):
    """The hostile 'degraded active bar' shape: ACTIVE status, nobody signed it."""
    forged = replace(
        make_bar(min_win_rate=0.10, derived_window=derived_window, temporal=bound_temporal),
        status=BarStatus.ACTIVE,
    )
    assert forged.status is BarStatus.ACTIVE
    assert forged.is_ratified is False

    evidence = _good_evidence(signal, holdout_window, ledger_trades, good_stats)
    decision = evaluate_evidence_against_bar(evidence, forged, now=NOW)
    assert decision.outcome is Outcome.BLOCK
    assert decision.reason is BlockReason.BAR_UNRATIFIED


# ---------------------------------------------------------------------------
# Bar completeness — Owner's placeholders
# ---------------------------------------------------------------------------


def test_unbound_temporal_contract_blocks(derived_window, unbound_temporal):
    """Owner's three items are unnamed, so the default bar cannot pass anything."""
    bar = make_bar(min_win_rate=0.10, derived_window=derived_window, temporal=unbound_temporal)
    active = _ratified(bar)

    unbound = active.temporal.unbound_fields()
    assert "heartbeat_bound_seconds" in unbound
    assert "grandfathering_ratified" in unbound

    signal = SignalRef("BTC/USDT", "cabal_breakout", "long")
    window = EvidenceWindow(
        label="w",
        start=datetime(2026, 10, 1, tzinfo=UTC),
        end=datetime(2026, 11, 1, tzinfo=UTC),
    )
    trades = [make_trade(is_win=True, net_pnl=10.0, day=1)]
    stats = SignalStats(signal, 0.10, 0.70, 0.9, 0.05, 5.0, True)
    evidence = compile_evidence(signal, trades, stats, window)

    decision = evaluate_evidence_against_bar(evidence, active, now=NOW)
    assert decision.outcome is Outcome.BLOCK
    assert decision.reason is BlockReason.BAR_INCOMPLETE


# ---------------------------------------------------------------------------
# Atomic swap
# ---------------------------------------------------------------------------


def test_rederivation_adds_a_pending_version_and_leaves_the_old_active(
    bound_temporal, derived_window
):
    registry = BarRegistry()
    registry.restore(_seeded("bar-1.0.0", derived_window=derived_window, temporal=bound_temporal))
    registry.add(
        make_bar(version="bar-1.1.0", min_win_rate=0.55, derived_window=derived_window,
                 temporal=bound_temporal)
    )

    # Old bar still governs; the new one is merely pending.
    assert registry.active_bar().version == "bar-1.0.0"
    assert [b.version for b in registry.pending_bars()] == ["bar-1.1.0"]
    assert len(registry) == 2


def test_ratification_swaps_atomically(bound_temporal, derived_window):
    registry = BarRegistry()
    registry.restore(_seeded("bar-1.0.0", derived_window=derived_window, temporal=bound_temporal))
    registry.add(
        make_bar(version="bar-1.1.0", min_win_rate=0.55, derived_window=derived_window,
                 temporal=bound_temporal)
    )

    promoted = registry.ratify("bar-1.1.0", ratified_by="owner", ratified_at=NOW)

    assert promoted.status is BarStatus.ACTIVE
    assert promoted.ratified_by == "owner"
    assert registry.active_bar().version == "bar-1.1.0"
    assert registry.get("bar-1.0.0").status is BarStatus.RETIRED
    assert registry.pending_bars() == ()


def test_failed_ratification_leaves_the_old_bar_active(bound_temporal, derived_window):
    """All-or-nothing: a rejected ratification must not disturb the active bar."""
    registry = BarRegistry()
    registry.restore(_seeded("bar-1.0.0", derived_window=derived_window, temporal=bound_temporal))
    registry.add(
        make_bar(version="bar-1.1.0", derived_window=derived_window, temporal=bound_temporal)
    )

    with pytest.raises(RatificationError):
        registry.ratify("bar-1.1.0", ratified_by="ava", ratified_at=NOW)

    assert registry.active_bar().version == "bar-1.0.0"
    assert registry.get("bar-1.1.0").status is BarStatus.PENDING


def test_non_owner_ratifier_is_refused(bound_temporal, derived_window):
    registry = BarRegistry()
    registry.add(
        make_bar(version="bar-2.0.0", derived_window=derived_window, temporal=bound_temporal)
    )
    for bad in ("ava", "tomoe", "", None, "OWNER"):
        with pytest.raises(RatificationError):
            registry.ratify("bar-2.0.0", ratified_by=bad, ratified_at=NOW)
    assert registry.active_bar() is None


def test_unratified_grandfathering_refuses_the_swap(derived_window, bound_temporal):
    """Owner has not ratified the swap semantics (spec §11 item 3) -> refuse."""
    unratified_gf = replace(bound_temporal, grandfathering_ratified=False)
    registry = BarRegistry()
    registry.add(
        make_bar(version="bar-3.0.0", derived_window=derived_window, temporal=unratified_gf)
    )

    with pytest.raises(RatificationError, match="grandfathering"):
        registry.ratify("bar-3.0.0", ratified_by="owner", ratified_at=NOW)
    assert registry.active_bar() is None


def test_ratification_with_unbound_placeholders_is_refused(derived_window, unbound_temporal):
    registry = BarRegistry()
    registry.add(
        make_bar(version="bar-4.0.0", derived_window=derived_window, temporal=unbound_temporal)
    )
    with pytest.raises(RatificationError, match="unbound temporal fields"):
        registry.ratify("bar-4.0.0", ratified_by="owner", ratified_at=NOW)
    assert registry.active_bar() is None


def test_ratifying_twice_is_refused(bound_temporal, derived_window):
    registry = BarRegistry()
    registry.add(
        make_bar(version="bar-5.0.0", derived_window=derived_window, temporal=bound_temporal)
    )
    registry.ratify("bar-5.0.0", ratified_by="owner", ratified_at=NOW)
    with pytest.raises(RatificationError):
        registry.ratify("bar-5.0.0", ratified_by="owner", ratified_at=NOW)


def test_grandfathering_does_not_rewrite_the_retired_bars_thresholds(
    bound_temporal, derived_window
):
    """The retired bar keeps its own numbers — nothing about it was rewritten."""
    registry = BarRegistry()
    registry.restore(
        _seeded("bar-1.0.0", min_win_rate=0.44, derived_window=derived_window,
                temporal=bound_temporal)
    )
    registry.add(
        make_bar(version="bar-1.1.0", min_win_rate=0.60, derived_window=derived_window,
                 temporal=bound_temporal)
    )
    registry.ratify("bar-1.1.0", ratified_by="owner", ratified_at=NOW)

    retired = registry.get("bar-1.0.0")
    assert retired.min_win_rate == 0.44
    assert retired.status is BarStatus.RETIRED
    assert retired.is_ratified is True


# ---------------------------------------------------------------------------
# Restore (replay / restart, NFR-4)
# ---------------------------------------------------------------------------


def test_restore_rejects_an_active_bar_without_a_ratification_record(
    derived_window, bound_temporal
):
    """A replay that finds ACTIVE-but-unsigned is corruption, not a valid state."""
    forged = replace(
        make_bar(version="forged", derived_window=derived_window, temporal=bound_temporal),
        status=BarStatus.ACTIVE,
    )
    registry = BarRegistry()
    with pytest.raises(RatificationError, match="without a ratification record"):
        registry.restore(forged)


def test_restore_rejects_a_second_active_bar(bound_temporal, derived_window):
    registry = BarRegistry()
    registry.restore(
        _seeded("one", derived_window=derived_window, temporal=bound_temporal)
    )
    with pytest.raises(RatificationError, match="already the active bar"):
        registry.restore(
            _seeded("two", derived_window=derived_window, temporal=bound_temporal)
        )


def test_registry_rejects_two_ratified_active_versions(bound_temporal, derived_window):
    registry = BarRegistry()
    registry.restore(
        _seeded("a", derived_window=derived_window, temporal=bound_temporal)
    )
    # Bypass restore()'s guard to simulate a corrupted store, then assert the
    # registry still refuses to pick a winner rather than choosing one.
    registry._versions["b"] = _seeded(  # noqa: SLF001 - deliberate corruption
        "b", derived_window=derived_window, temporal=bound_temporal
    )
    with pytest.raises(RatificationError, match="multiple ratified ACTIVE"):
        registry.active_bar()


# ---------------------------------------------------------------------------
# TTL / bar expiry / evidence staleness
# ---------------------------------------------------------------------------


def test_bar_passes_before_expiry_and_blocks_at_it(
    signal, holdout_window, ledger_trades, good_stats, derived_window, bound_temporal
):
    active = _seeded(
        derived_window=derived_window, temporal=bound_temporal, at=NOW - timedelta(days=1)
    )
    evidence = _good_evidence(signal, holdout_window, ledger_trades, good_stats)

    ttl = bound_temporal.bar_expiry_seconds
    before = evaluate_evidence_against_bar(evidence, active, now=NOW)
    assert before.outcome is Outcome.PASS

    after = evaluate_evidence_against_bar(evidence, active, now=NOW + timedelta(seconds=ttl))
    assert after.outcome is Outcome.BLOCK
    assert after.reason is BlockReason.BAR_EXPIRED


def test_stale_evidence_window_blocks(
    signal, holdout_window, ledger_trades, good_stats, derived_window, bound_temporal
):
    """The evidence window's own age is bounded by the ratified bar (GATE-2)."""
    # A tight max-evidence-age, with bar expiry far in the future so that the
    # staleness rule — not bar expiry — is what actually blocks.
    temporal = replace(bound_temporal, evidence_window_max_age_seconds=3600)
    active = _seeded(derived_window=derived_window, temporal=temporal, at=NOW)
    evidence = _good_evidence(signal, holdout_window, ledger_trades, good_stats)

    # Inside the window (its end is still ahead of `now`), the evidence is fresh.
    assert evaluate_evidence_against_bar(evidence, active, now=NOW).outcome is Outcome.PASS

    # Two hours after the window closed: age 7200s > max age 3600s.
    after_close = holdout_window.end + timedelta(hours=2)
    stale = evaluate_evidence_against_bar(evidence, active, now=after_close)
    assert stale.outcome is Outcome.BLOCK
    assert stale.reason is BlockReason.EVIDENCE_STALE


def test_evidence_staleness_is_distinguished_from_bar_expiry(
    signal, holdout_window, ledger_trades, good_stats, derived_window, bound_temporal
):
    """A stale window on a still-valid bar blocks as EVIDENCE_STALE, not BAR_EXPIRED."""
    temporal = replace(bound_temporal, evidence_window_max_age_seconds=3600)
    active = _seeded(derived_window=derived_window, temporal=temporal, at=NOW)
    evidence = _good_evidence(signal, holdout_window, ledger_trades, good_stats)

    decision = evaluate_evidence_against_bar(
        evidence, active, now=holdout_window.end + timedelta(seconds=3601)
    )
    assert decision.reason is BlockReason.EVIDENCE_STALE
    # The bar itself is nowhere near expiry here.
    assert active.expires_at() > holdout_window.end


# ---------------------------------------------------------------------------
# NFR-3 — bounds are data, never code constants
# ---------------------------------------------------------------------------


def test_sign_off_ttl_and_heartbeat_bound_are_carried_not_invented(
    derived_window, unbound_temporal, bound_temporal
):
    assert unbound_temporal.sign_off_ttl_seconds is None
    assert unbound_temporal.heartbeat_bound_seconds is None
    assert bound_temporal.sign_off_ttl_seconds is not None
    assert bound_temporal.heartbeat_bound_seconds is not None
