"""Card A1 (4aca247b) scoped tests: per-account demo-roster pid lock.

HR5-scoped: exercises only the lock-path derivation, account-id
validation, and real fcntl lock semantics against ``tmp_path`` trees —
no broker socket, no credential store, no live dial, no systemd.

ADR-1 (card A1 re-scope): one runner process PER ACCOUNT.
  * distinct accounts → distinct lock paths, cross-account second start
    ALLOWED at the lock level;
  * same account → same lock path, duplicate start REFUSED.
"""
import importlib.util
import sys
from pathlib import Path

import pytest

from tests.fixtures.synthetic_ids import SYNTHETIC_ACCOUNT_A, SYNTHETIC_ACCOUNT_B, SYNTHETIC_ACCOUNT_C  # noqa: F401 (synthetic namespace, card 62fd6b7c)
REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "src" / "forex_bot"))

_SPEC = importlib.util.spec_from_file_location(
    "run_wave5_paper_demo", REPO / "src" / "forex_bot" / "run_wave5_paper_demo.py"
)
mod = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(mod)

from adapters.ctrader.pid_guard import acquire_pid_lock  # noqa: E402

ACCT_SLOT_A = int(SYNTHETIC_ACCOUNT_A)  # fake test id (card b3a20b79: real numbers never in tracked files)


# ── per-account lock-path derivation ────────────────────────────────────

def test_lock_paths_distinct_per_account(tmp_path):
    a = mod.demo_roster_lock_path(tmp_path, "ACCT_SLOT_A")
    b = mod.demo_roster_lock_path(tmp_path, "ACCT_SLOT_B")
    assert a != b
    assert a == tmp_path / "data" / "wave5_demo_paper_ACCT_SLOT_A.pid"
    assert b == tmp_path / "data" / "wave5_demo_paper_ACCT_SLOT_B.pid"


def test_account_id_from_config_prefers_account_key(tmp_path):
    # non-slot numeric ids pass through unchanged
    assert mod._account_id_from_config({"account": ACCT_SLOT_A}, repo_root=tmp_path) == str(ACCT_SLOT_A)
    assert mod._account_id_from_config({"account_id": ACCT_SLOT_A}, repo_root=tmp_path) == str(ACCT_SLOT_A)
    # slot tokens resolve via the gitignored local config (fake id, tmp tree)
    slot_b = tmp_path / "config" / "engines" / "slot-b"
    slot_b.mkdir(parents=True)
    (slot_b / "account.local.yaml").write_text('account_id: "' + SYNTHETIC_ACCOUNT_B + '"\nslot: ACCT_SLOT_B\n')
    assert mod._account_id_from_config({"account_id": "ACCT_SLOT_B"}, repo_root=tmp_path) == SYNTHETIC_ACCOUNT_B


@pytest.mark.parametrize("bad", [
    "../../etc/passwd",
    "a/b",
    "a\\b",
    "..",
    ".",
    "ACCT_SLOT_A;",
    "acct id",
    "",
])
def test_unsafe_account_id_fails_closed(bad):
    with pytest.raises(SystemExit) as exc:
        mod._account_id_from_config({"account": bad})
    assert exc.value.code == 2


def test_missing_account_id_fails_closed():
    with pytest.raises(SystemExit) as exc:
        mod._account_id_from_config({})
    assert exc.value.code == 2


def test_lock_path_helper_rejects_unsafe_id_standalone(tmp_path):
    with pytest.raises(ValueError):
        mod.demo_roster_lock_path(tmp_path, "../escape")


# ── real fcntl lock semantics (no broker, tmp_path only) ────────────────

def test_same_account_duplicate_start_refused(tmp_path):
    lock = mod.demo_roster_lock_path(tmp_path, "ACCT_SLOT_A")
    with acquire_pid_lock(lock) as first:
        first.write_pid()
        # A second same-account start hits the SAME lock path and is
        # refused (pid_guard exits 1 on a live holder).
        with pytest.raises(SystemExit) as exc:
            with acquire_pid_lock(lock) as second:
                second.write_pid()
        assert exc.value.code == 1


def test_cross_account_second_start_allowed_at_lock_level(tmp_path):
    lock_a = mod.demo_roster_lock_path(tmp_path, "ACCT_SLOT_A")
    lock_b = mod.demo_roster_lock_path(tmp_path, "ACCT_SLOT_B")
    with acquire_pid_lock(lock_a) as a:
        a.write_pid()
        # Different account → different lock path → NOT refused.
        with acquire_pid_lock(lock_b) as b:
            b.write_pid()
            assert a._path != b._path


def test_legacy_mode_keeps_fixed_lock_path(tmp_path):
    # --legacy keeps the historical fixed path (backward compat).
    assert (tmp_path / mod.DEMO_ROSTER_LOCK) == tmp_path / "data" / "wave5_demo_paper.pid"


def test_main_wires_per_account_lock_from_config(tmp_path, monkeypatch, caplog):
    """main() derives the per-account lock path from the --config file."""
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    cfg = cfg_dir / "demo-roster.yaml"
    cfg.write_text("schema: demo_roster_v1\naccount: 'ACCT_SLOT_B'\n"
                   "strategies: []\n")

    import adapters.ctrader.pid_guard as pg  # noqa: F401  (existence probe)

    class _FakeGuard:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def write_pid(self):
            pass

    seen = {}

    def _fake_acquire(path):
        seen["lock"] = Path(path)
        return _FakeGuard()

    # slot token resolves via the tmp tree's gitignored local config
    slot_b = tmp_path / "config" / "engines" / "slot-b"
    slot_b.mkdir(parents=True)
    (slot_b / "account.local.yaml").write_text('account_id: "' + SYNTHETIC_ACCOUNT_B + '"\nslot: ACCT_SLOT_B\n')
    monkeypatch.setattr(mod, "REPO", tmp_path)

    # main imported acquire_pid_lock by-name → patch on the runner module.
    monkeypatch.setattr(mod, "acquire_pid_lock", _fake_acquire)

    # _run loads the credential store before dry-run exits; stub _run
    # entirely: this test targets main's lock wiring only.
    monkeypatch.setattr(mod, "_run", lambda args: 0)
    monkeypatch.setattr(mod, "_canonical_root", lambda: tmp_path)
    rc = mod.main(["--config", str(cfg), "--dry-run"])
    assert rc == 0
    assert seen["lock"] == tmp_path / "data" / f"wave5_demo_paper_{SYNTHETIC_ACCOUNT_B}.pid"


# ── Card 4ae2b460: runner yaml -> ForwardTestConfig account seam ─────────
# The live 2026-11-30 19:58Z wrong-account subscription: the runner built
# ForwardTestConfig WITHOUT account=, so the roster yaml's `account:` key
# never reached the engine and BrokerSpotFeed subscribed account_id=None
# (broker default = primary). These tests drive the REAL
# _load_roster_config -> _run -> ForwardTestConfig path — the seam card
# 3ebc5f12's engine-side tests missed. Fake id only; no broker socket, no
# credentials, no systemd.

def _capture_config_from_yaml(tmp_path, monkeypatch, yaml_text):
    import argparse
    from types import SimpleNamespace

    cfg = tmp_path / "config" / "demo-roster.yaml"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(yaml_text)
    captured = {}

    class _FakeConfig:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    def _fake_roster(_cfg):
        strat = SimpleNamespace(name="fake-strategy")
        return [strat], ["EURUSD"], 15, {"EURUSD": 15}

    monkeypatch.setattr(mod, "_build_strategies_roster", _fake_roster)
    monkeypatch.setattr(mod, "ForwardTestConfig", _FakeConfig)
    monkeypatch.setattr(mod, "_load_symbol_lot_sizes", lambda: None)
    # Credential gate (RULE #2) is upstream of the config seam — stub it
    # with fake values (no digits, no real store access).
    monkeypatch.setattr(
        mod, "CredentialManager",
        lambda **_kw: SimpleNamespace(
            legacy_env_keys=lambda: [],
            load=lambda: {f: "fake-test-value"
                          for f in mod._REQUIRED_CREDENTIAL_FIELDS},
        ),
    )
    args = argparse.Namespace(config=cfg, transport="broker", legacy=False,
                              dry_run=True)
    rc = mod._run(args)
    return rc, captured


def test_runner_passes_yaml_numeric_account_to_engine(tmp_path, monkeypatch):
    yaml_text = ("schema: demo_roster_v1\n"
                 f"account: '{ACCT_SLOT_A}'\n"
                 "transport: broker\n"
                 "strategies: []\n")
    rc, captured = _capture_config_from_yaml(tmp_path, monkeypatch, yaml_text)
    assert rc == 0
    assert captured["account"] == str(ACCT_SLOT_A)


def test_runner_account_id_alias_key_honored(tmp_path, monkeypatch):
    yaml_text = ("schema: demo_roster_v1\n"
                 "account_id: ACCT_SLOT_B\n"
                 "transport: broker\n"
                 "strategies: []\n")
    rc, captured = _capture_config_from_yaml(tmp_path, monkeypatch, yaml_text)
    assert rc == 0
    assert captured["account"] == "ACCT_SLOT_B"


def test_runner_without_account_key_leaves_account_none(tmp_path, monkeypatch):
    yaml_text = "schema: demo_roster_v1\ntransport: broker\nstrategies: []\n"
    rc, captured = _capture_config_from_yaml(tmp_path, monkeypatch, yaml_text)
    assert rc == 0
    assert captured["account"] is None
