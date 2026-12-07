"""Per-account artifacts/state scoping + account_id ledger rows (card 0d5597f6).

Root cause this card removes: the two roster units share ONE working
directory, so every cwd-relative artifact path (``data/rsi_v2/live``,
``data/blend_position_context.jsonl``) resolved to the SAME file for two
different broker accounts — slot-B restored slot-A's ladder snapshot, and
the ledger rows carried no account field at all.

Proven here (no live services, no repo ``data/`` writes):

* the live artifacts dir, the ladder-state snapshot and the durable
  position-context store resolve PER ACCOUNT (disjoint paths);
* a deployment pinned to the shared legacy dir keeps that dir readable
  (slot-A history is not orphaned) — the pinned path wins verbatim;
* an UNRESOLVABLE slot alias fails CLOSED on the numeric account id
  (never a fabricated id, never the broker's default account);
* every emitted fill / close / rejection row carries ``account_id``;
* the ladder state path of two accounts never coincide, so slot-B can
  never restore slot-A's snapshot.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[3]
SRC_FOREX_BOT = REPO / "src" / "forex_bot"
for _p in (str(REPO / "scripts"), str(REPO / "src"), str(SRC_FOREX_BOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from forward_test.blend_runner import (  # noqa: E402
    BlendForwardTestRunner,
    account_scoped_live_dir,
    account_scoped_position_context_path,
    legacy_shared_deployment,
    resolve_account_scope,
)
from rsi_v2.contract import validate_row  # noqa: E402

ACCOUNT_A = "46877902"
ACCOUNT_B = "49738376"
SLOT_B = "ACCT_SLOT_B"

SIGNAL_TS = datetime(2026, 11, 24, 12, 15, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _build_runner(tmp_path: Path, *, live_dir: Path | None = None,
                  account_id: str | None = None,
                  scope_key: str | None = None) -> BlendForwardTestRunner:
    config = {
        "account_balance": 10_000.0,
        "risk_per_trade_pct": 0.005,
        "daily_risk_cap_pct": 0.03,
        "spread_pips": {},
        "state_path": str(tmp_path / "risk_state.json"),
        "stats_log_path": str(tmp_path / "signal_stats.jsonl"),
    }
    if live_dir is not None:
        config["rsi_v2_live_artifacts_dir"] = str(live_dir)
    if account_id is not None:
        config["account_id"] = account_id
    if scope_key is not None:
        config["account_scope_key"] = scope_key
    return BlendForwardTestRunner(config=config)


def _make_signal_data(confidence: float = 0.65) -> dict:
    return {
        "strategy_id": "srmr_plus",
        "symbol": "XAUUSD",
        "direction": "LONG",
        "entry_price": 2000.0,
        "stop_loss": 1995.0,
        "take_profit": 2010.0,
        "confidence": confidence,
        "spread": 0.5,
        "timestamp": SIGNAL_TS,
    }


def _rows(live_dir: Path) -> list[dict]:
    path = live_dir / "tft_trade_v1.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _local_slot_config(root: Path, slot_letter: str, account_id: str) -> None:
    """Write the gitignored-style local slot config (0600 content).

    ``slot_letter`` is the single letter after ``ACCT_SLOT_`` (e.g. ``b``),
    matching :func:`forex_bot.slot_accounts.slot_dir`.
    """
    d = root / "config" / "engines" / f"slot-{slot_letter.lower()}"
    d.mkdir(parents=True, exist_ok=True)
    (d / "account.local.yaml").write_text(
        f'account_id: "{account_id}"\nslot: ACCT_SLOT_{slot_letter.upper()}\n',
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# account resolution — fail-closed, no fabricated ids
# ---------------------------------------------------------------------------
def test_numeric_account_resolves_to_itself():
    account_id, scope = resolve_account_scope(ACCOUNT_B)
    assert account_id == ACCOUNT_B
    assert scope == ACCOUNT_B


def test_slot_alias_resolves_through_local_config(tmp_path):
    _local_slot_config(tmp_path, "b", ACCOUNT_B)
    account_id, scope = resolve_account_scope(SLOT_B, tmp_path)
    assert account_id == ACCOUNT_B
    assert scope == ACCOUNT_B


def test_unresolvable_slot_alias_fails_closed(tmp_path):
    """A missing local config must NOT yield a fabricated account id and
    must NOT fall back to the broker's default account."""
    account_id, scope = resolve_account_scope(SLOT_B, tmp_path)
    assert account_id is None, "unresolved alias must not claim an account id"
    # The scope key stays per-account-unique (the sanitized alias token) —
    # never a shared key.
    assert scope == SLOT_B


def test_empty_account_resolves_to_nothing():
    assert resolve_account_scope("") == (None, None)
    assert resolve_account_scope(None) == (None, None)


# ---------------------------------------------------------------------------
# artifact / state path scoping — disjoint per account
# ---------------------------------------------------------------------------
def test_live_dir_is_per_account_and_disjoint():
    dir_a = account_scoped_live_dir(ACCOUNT_A)
    dir_b = account_scoped_live_dir(ACCOUNT_B)
    assert dir_a != dir_b
    assert dir_a.name == ACCOUNT_A
    assert dir_b.name == ACCOUNT_B
    assert str(dir_b) == f"data/rsi_v2/live/{ACCOUNT_B}"


def test_pinned_legacy_dir_wins_verbatim():
    """Slot-A's existing live dir stays readable: an explicit
    RSI_V2_LIVE_ARTIFACTS_DIR pin is used verbatim (never re-scoped)."""
    pinned = "/home/ava-agent/services/ayumi-engine/data/rsi_v2/live"
    assert account_scoped_live_dir(ACCOUNT_A, pinned) == Path(pinned)
    assert account_scoped_live_dir(ACCOUNT_B, pinned) == Path(pinned)


def test_position_context_path_is_per_account_and_disjoint():
    path_a = account_scoped_position_context_path(ACCOUNT_A)
    path_b = account_scoped_position_context_path(ACCOUNT_B)
    assert path_a != path_b
    assert ACCOUNT_A in path_a
    assert ACCOUNT_B in path_b


def test_legacy_shared_position_context_only_for_pinned_deployment(monkeypatch):
    monkeypatch.delenv("RSI_V2_LIVE_ARTIFACTS_DIR", raising=False)
    assert legacy_shared_deployment() is False
    assert account_scoped_position_context_path(ACCOUNT_B) != (
        "data/blend_position_context.jsonl"
    )
    monkeypatch.setenv("RSI_V2_LIVE_ARTIFACTS_DIR", "/tmp/legacy-live")
    assert legacy_shared_deployment() is True
    assert account_scoped_position_context_path(
        ACCOUNT_B, legacy_shared=True
    ) == "data/blend_position_context.jsonl"


# ---------------------------------------------------------------------------
# runner wiring — per-account dirs, no dormant emission
# ---------------------------------------------------------------------------
def test_runner_derives_per_account_live_dir(tmp_path, monkeypatch):
    """With no pinned dir, a scoped runner KEEPS its live emission (ladder
    gate C + ledger rows) instead of going dormant — the slot-B defect."""
    monkeypatch.delenv("RSI_V2_LIVE_ARTIFACTS_DIR", raising=False)
    monkeypatch.chdir(tmp_path)  # the derived dir is RELATIVE — keep it in tmp
    runner = _build_runner(tmp_path, account_id=ACCOUNT_B)
    assert runner._live_emission_dir == f"data/rsi_v2/live/{ACCOUNT_B}"
    assert runner._get_live_emitter() is not None


def test_two_runners_write_disjoint_artifacts(tmp_path, monkeypatch):
    monkeypatch.delenv("RSI_V2_LIVE_ARTIFACTS_DIR", raising=False)
    monkeypatch.delenv("BLEND_POSITION_CONTEXT_PATH", raising=False)
    runner_a = _build_runner(tmp_path, account_id=ACCOUNT_A)
    runner_b = _build_runner(tmp_path, account_id=ACCOUNT_B)
    assert runner_a._live_emission_dir != runner_b._live_emission_dir
    assert runner_a._position_context_path != runner_b._position_context_path
    assert ACCOUNT_A in runner_a._position_context_path
    assert ACCOUNT_B in runner_b._position_context_path


def test_runner_position_context_is_per_account(tmp_path, monkeypatch):
    monkeypatch.delenv("RSI_V2_LIVE_ARTIFACTS_DIR", raising=False)
    monkeypatch.delenv("BLEND_POSITION_CONTEXT_PATH", raising=False)
    runner = _build_runner(tmp_path, account_id=ACCOUNT_B)
    assert runner._position_context_path == (
        f"data/blend_position_context/{ACCOUNT_B}.jsonl"
    )


def test_unscoped_runner_keeps_legacy_defaults(tmp_path, monkeypatch):
    """No account, no pinned dir → the historic single-account defaults
    (zero behavior change for legacy deployments)."""
    monkeypatch.delenv("RSI_V2_LIVE_ARTIFACTS_DIR", raising=False)
    monkeypatch.delenv("BLEND_POSITION_CONTEXT_PATH", raising=False)
    runner = _build_runner(tmp_path)
    assert runner._live_emission_dir == ""
    assert runner._position_context_path == "data/blend_position_context.jsonl"


# ---------------------------------------------------------------------------
# ledger rows carry account_id
# ---------------------------------------------------------------------------
def test_emitted_rows_carry_account_id(tmp_path):
    live_dir = tmp_path / "live"
    runner = _build_runner(tmp_path, live_dir=live_dir, account_id=ACCOUNT_B)
    signal_data = _make_signal_data()
    order = runner.on_signal("srmr_plus", signal_data)
    assert not order.rejected
    signal_id = runner.make_signal_id(
        runner._adapter.adapt_signal("srmr_plus", signal_data)
    )
    runner.register_position_mapping("pos-77", signal_id)
    runner.on_fill(signal_id, fill_price=2005.0, pnl=25.0)

    rows = _rows(live_dir)
    assert len(rows) == 2, f"expected fill + close rows, got {len(rows)}"
    for row in rows:
        assert row["account_id"] == ACCOUNT_B, (
            f"{row['event']} row has no account attribution: {row.get('account_id')!r}"
        )
        # The extra top-level field must not break the contract gate.
        validate_row(row, strict_features=False)


def test_rejection_row_carries_account_id(tmp_path):
    live_dir = tmp_path / "live"
    runner = _build_runner(tmp_path, live_dir=live_dir, account_id=ACCOUNT_A)
    order = runner.on_signal("srmr_plus", _make_signal_data(confidence=0.05))
    assert order.rejected
    rows = _rows(live_dir)
    assert len(rows) == 1
    assert rows[0]["event"] == "rejection"
    assert rows[0]["account_id"] == ACCOUNT_A
    validate_row(rows[0], strict_features=False)


def test_rows_without_account_keep_the_pre_card_shape(tmp_path):
    """No resolved account → the row shape is unchanged (honest absence,
    never a fabricated account)."""
    live_dir = tmp_path / "live"
    runner = _build_runner(tmp_path, live_dir=live_dir)
    runner.on_signal("srmr_plus", _make_signal_data(confidence=0.05))
    rows = _rows(live_dir)
    assert len(rows) == 1
    assert "account_id" not in rows[0] or rows[0]["account_id"] is None


def test_two_accounts_write_disjoint_ledgers(tmp_path, monkeypatch):
    """Two runners, two accounts, two artifacts dirs — each ledger carries
    only its own account's rows."""
    monkeypatch.delenv("RSI_V2_LIVE_ARTIFACTS_DIR", raising=False)
    dir_a = tmp_path / ACCOUNT_A
    dir_b = tmp_path / ACCOUNT_B
    runner_a = _build_runner(tmp_path, live_dir=dir_a, account_id=ACCOUNT_A)
    runner_b = _build_runner(tmp_path, live_dir=dir_b, account_id=ACCOUNT_B)
    runner_a.on_signal("srmr_plus", _make_signal_data(confidence=0.05))
    runner_b.on_signal("srmr_plus", _make_signal_data(confidence=0.05))
    assert {r["account_id"] for r in _rows(dir_a)} == {ACCOUNT_A}
    assert {r["account_id"] for r in _rows(dir_b)} == {ACCOUNT_B}


# ---------------------------------------------------------------------------
# ladder state — per account, no slot-A → slot-B restore
# ---------------------------------------------------------------------------
def _engine_module():
    return pytest.importorskip(
        "adapters.ctrader.forward_test_engine",
        reason="ctrader_open_api / engine deps not installed on this lane",
    )


class _EngineStub:
    """Minimal stand-in for a ForwardTestEngine instance.

    The ladder-state path resolution is a PURE function of
    ``self._config`` (+ env), so a stub carrying the config is enough to
    exercise it without constructing the engine (no broker, no feed).
    """

    def __init__(self, engine_cls, account: str | None,
                 ladder_state_path: str | None = None):
        self._engine_cls = engine_cls
        self._config = SimpleNamespace(
            account=account,
            ladder_state_path=ladder_state_path,
        )

    def _account_scope_key(self):
        return self._engine_cls._account_scope_key(self)


def _engine_stub(account: str | None, *, ladder_state_path: str | None = None):
    module = _engine_module()
    engine_cls = module.ForwardTestEngine
    return engine_cls, _EngineStub(engine_cls, account, ladder_state_path)

def test_ladder_state_path_is_per_account(monkeypatch):
    monkeypatch.delenv("RSI_V2_LIVE_ARTIFACTS_DIR", raising=False)
    monkeypatch.delenv("AYUMI_ROSTER_ACCOUNT", raising=False)
    engine_cls, stub_a = _engine_stub(ACCOUNT_A)
    engine_cls, stub_b = _engine_stub(ACCOUNT_B)
    path_a = engine_cls._ladder_state_path(stub_a)
    path_b = engine_cls._ladder_state_path(stub_b)
    assert path_a != path_b
    assert ACCOUNT_A in str(path_a)
    assert ACCOUNT_B in str(path_b)


def test_ladder_state_path_never_restores_the_other_account(monkeypatch, tmp_path):
    """Slot-A's snapshot file must not be the file slot-B reads."""
    monkeypatch.delenv("RSI_V2_LIVE_ARTIFACTS_DIR", raising=False)
    monkeypatch.delenv("AYUMI_ROSTER_ACCOUNT", raising=False)
    monkeypatch.chdir(tmp_path)  # the derived path is RELATIVE — keep it in tmp
    engine_cls, stub_a = _engine_stub(ACCOUNT_A)
    engine_cls, stub_b = _engine_stub(ACCOUNT_B)
    path_a = engine_cls._ladder_state_path(stub_a)
    path_b = engine_cls._ladder_state_path(stub_b)
    # Simulate slot-A's snapshot on disk and prove slot-B's path does not
    # point at it.
    path_a.parent.mkdir(parents=True, exist_ok=True)
    path_a.write_text(
        json.dumps({"snapshots": [{"position_id": "111", "volume": 1.0}]}),
        encoding="utf-8",
    )
    assert path_b != path_a
    assert not path_b.exists(), "slot-B must not see slot-A's ladder snapshot"


def test_ladder_state_path_honours_pins(monkeypatch):
    """An explicit config pin and an env pin both win verbatim (legacy
    deployments keep their history readable)."""
    engine_cls, stub = _engine_stub(
        ACCOUNT_A, ladder_state_path="/opt/explicit/ladder_state.json",
    )
    assert str(engine_cls._ladder_state_path(stub)) == (
        "/opt/explicit/ladder_state.json"
    )
    monkeypatch.setenv("RSI_V2_LIVE_ARTIFACTS_DIR", "/tmp/legacy-live")
    engine_cls, stub2 = _engine_stub(ACCOUNT_A)
    assert str(engine_cls._ladder_state_path(stub2)) == (
        "/tmp/legacy-live/ladder_state.json"
    )


def test_engine_slot_alias_scope_is_fail_closed(monkeypatch, tmp_path):
    """An unresolved alias yields a per-account-unique scope key, never a
    shared one and never a fabricated numeric id."""
    monkeypatch.delenv("RSI_V2_LIVE_ARTIFACTS_DIR", raising=False)
    monkeypatch.delenv("AYUMI_ROSTER_ACCOUNT", raising=False)
    engine_cls, stub = _engine_stub(SLOT_B)
    scope = engine_cls._account_scope_key(stub)
    assert scope == SLOT_B
