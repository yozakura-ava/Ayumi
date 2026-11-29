"""KillSwitch boot-time config tests (card c92b27ca, REQ AME-3/6).

Covers the post-move config surface:
- the self-contained loader ``risk.kill_switch_config.load_kill_switch_thresholds``
  (per-account ``config/engines/<account>/guardrails.yaml`` ``kill_switch``
  section; example yaml exercised ONLY via tmp_path — no sample file is
  committed),
- ame_engine boot()/main() wiring (thresholds reach the live KillSwitch),
- the never-apply discipline AC3: a watched-config apply can NEVER set or
  unlatch kill-state, thresholds are boot-time only, latch persists across
  restart, corrupt kill-state loads LATCHED, clear() stays human-only.

SESSION GATE: mock-session only, zero network, no contact with account
ACCT_SLOT_A (the main() smoke below rides --mock --once exactly like
tests/test_ame_boot.py).
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

import ame_control_plane as acp
import ame_engine as ame
import ame_kill_switch as akill
import ame_session_layer as asl
import ame_slots as aslots
from risk.kill_switch_config import (
    DEFAULT_CONSECUTIVE_REJECTIONS,
    DEFAULT_DAILY_LOSS_FRACTION,
    DEFAULT_TOTAL_DD_FRACTION,
    KillSwitchConfigError,
    KillSwitchThresholds,
    load_kill_switch_thresholds,
)

NOW = datetime(2026, 11, 26, 12, 0, tzinfo=timezone.utc)

#: The account-two ARMED values (card AC4) — these must land via CONFIG,
#: never via changed code defaults.
ACCOUNT_TWO_ARMED = {"daily_loss_fraction": 0.027, "total_dd_fraction": 0.09,
                     "consecutive_rejections": 5}


def _write_guardrails(tmp_path: Path, kill_switch_section) -> Path:
    path = tmp_path / "config" / "engines" / "424242" / "guardrails.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = {"kill_switch": kill_switch_section}
    if kill_switch_section is None:
        doc = {}
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# Loader — defaults, partial config, armed config
# ---------------------------------------------------------------------------


class TestLoaderDefaults:
    def test_missing_file_is_legal_defaults(self, tmp_path):
        """Unconfigured account: posture-A behavior byte-identical (AC1/AC4)."""
        thresholds = load_kill_switch_thresholds(tmp_path / "nope" / "guardrails.yaml")
        assert thresholds == KillSwitchThresholds()
        assert thresholds.daily_loss_fraction == 0.027
        assert thresholds.total_dd_fraction == 0.09
        assert thresholds.consecutive_rejections == 5
        assert DEFAULT_DAILY_LOSS_FRACTION == 0.027
        assert DEFAULT_TOTAL_DD_FRACTION == 0.09
        assert DEFAULT_CONSECUTIVE_REJECTIONS == 5

    def test_empty_yaml_file_is_defaults(self, tmp_path):
        path = tmp_path / "guardrails.yaml"
        path.write_text("", encoding="utf-8")
        assert load_kill_switch_thresholds(path) == KillSwitchThresholds()

    def test_missing_section_is_defaults(self, tmp_path):
        path = _write_guardrails(tmp_path, None)
        path.write_text(yaml.safe_dump({"comment": "no kill_switch yet"}), encoding="utf-8")
        assert load_kill_switch_thresholds(path) == KillSwitchThresholds()

    def test_null_section_is_defaults(self, tmp_path):
        path = _write_guardrails(tmp_path, None)
        path.write_text("kill_switch:\n", encoding="utf-8")  # key present, null value
        assert load_kill_switch_thresholds(path) == KillSwitchThresholds()

    def test_partial_section_fills_defaults_per_key(self, tmp_path):
        path = _write_guardrails(tmp_path, {"daily_loss_fraction": 0.02})
        thresholds = load_kill_switch_thresholds(path)
        assert thresholds.daily_loss_fraction == 0.02
        assert thresholds.total_dd_fraction == 0.09
        assert thresholds.consecutive_rejections == 5


class TestLoaderArmedConfig:
    def test_account_two_armed_values_land_via_config(self, tmp_path):
        """AC4: 2.7% / 9% / 5 come from the yaml, not from changed code."""
        path = _write_guardrails(tmp_path, ACCOUNT_TWO_ARMED)
        thresholds = load_kill_switch_thresholds(path)
        assert thresholds.daily_loss_fraction == 0.027
        assert thresholds.total_dd_fraction == 0.09
        assert thresholds.consecutive_rejections == 5
        # And a DIFFERENT armed account proves config actually drives values:
        other = _write_guardrails(
            tmp_path / "other",
            {"daily_loss_fraction": 0.02, "total_dd_fraction": 0.08,
             "consecutive_rejections": 3},
        )
        assert load_kill_switch_thresholds(other) == KillSwitchThresholds(
            daily_loss_fraction=0.02, total_dd_fraction=0.08, consecutive_rejections=3
        )

    def test_example_yaml_document_shape(self, tmp_path):
        """The documented example yaml (as an operator would write it)."""
        path = tmp_path / "guardrails.yaml"
        path.write_text(
            "# per-account guardrails (boot-time)\n"
            "kill_switch:\n"
            "  daily_loss_fraction: 0.027   # latch at >= 2.7% daily loss\n"
            "  total_dd_fraction: 0.09      # latch at >= 9% total drawdown\n"
            "  consecutive_rejections: 5    # latch at >= 5 consecutive rejects\n",
            encoding="utf-8",
        )
        assert load_kill_switch_thresholds(path) == KillSwitchThresholds()


class TestLoaderRejects:
    @pytest.mark.parametrize(
        "section",
        [
            {"daily_loss_fraction": 0},
            {"daily_loss_fraction": 1},
            {"daily_loss_fraction": 1.5},
            {"daily_loss_fraction": -0.02},
            {"daily_loss_fraction": "0.027"},
            {"daily_loss_fraction": True},
            {"total_dd_fraction": 0},
            {"total_dd_fraction": 1},
            {"total_dd_fraction": "0.09"},
            {"consecutive_rejections": 0},
            {"consecutive_rejections": -1},
            {"consecutive_rejections": 2.5},
            {"consecutive_rejections": "5"},
            {"consecutive_rejections": True},
            {"daily_loss_fractions": 0.02},  # typo: unknown key must reject
            {"mode": "live"},  # a never-apply key sneaking into guardrails
        ],
    )
    def test_invalid_section_fails_loud(self, tmp_path, section):
        path = _write_guardrails(tmp_path, section)
        with pytest.raises(KillSwitchConfigError):
            load_kill_switch_thresholds(path)

    def test_section_not_a_mapping_rejects(self, tmp_path):
        path = _write_guardrails(tmp_path, ["daily_loss_fraction"])
        with pytest.raises(KillSwitchConfigError):
            load_kill_switch_thresholds(path)

    def test_broken_yaml_rejects(self, tmp_path):
        path = tmp_path / "guardrails.yaml"
        path.write_text("kill_switch: {broken", encoding="utf-8")
        with pytest.raises(KillSwitchConfigError):
            load_kill_switch_thresholds(path)

    def test_top_level_scalar_rejects(self, tmp_path):
        path = tmp_path / "guardrails.yaml"
        path.write_text("- just\n- a\n- list\n", encoding="utf-8")
        with pytest.raises(KillSwitchConfigError):
            load_kill_switch_thresholds(path)

    def test_unreadable_file_rejects(self, tmp_path):
        # A DIRECTORY at the path makes every read fail (root ignores mode bits,
        # so permissions are not a reliable unreadable sim).
        d = tmp_path / "guardrails.yaml"
        d.mkdir()
        with pytest.raises(KillSwitchConfigError, match="unreadable"):
            load_kill_switch_thresholds(d)


# ---------------------------------------------------------------------------
# ame_engine wiring — boot() and main() (AC2)
# ---------------------------------------------------------------------------


def _mock_engine(tmp_path, thresholds=None):
    cfg = acp.AMEConfig(account_id=424242, mode="demo", log_dir=tmp_path / "logs")
    return ame.AMEEngine(
        cfg, session_layer=asl.MockSessionLayer(), kill_switch_thresholds=thresholds
    )


class TestBootWiring:
    def test_boot_unconfigured_uses_posture_a_defaults(self, tmp_path):
        engine = _mock_engine(tmp_path)
        try:
            assert engine.boot() == ame.EXIT_OK
            assert engine._kill_switch.status()["latch_triggers"] == {
                "daily_loss_fraction": 0.027,
                "total_dd_fraction": 0.09,
                "consecutive_rejections": 5,
            }
        finally:
            engine.shutdown()

    def test_boot_passes_configured_thresholds_to_kill_switch(self, tmp_path):
        thresholds = KillSwitchThresholds(
            daily_loss_fraction=0.01, total_dd_fraction=0.02, consecutive_rejections=3
        )
        engine = _mock_engine(tmp_path, thresholds)
        try:
            assert engine.boot() == ame.EXIT_OK
            assert engine._kill_switch.status()["latch_triggers"] == {
                "daily_loss_fraction": 0.01,
                "total_dd_fraction": 0.02,
                "consecutive_rejections": 3,
            }
            # The live switch evaluates against the CONFIGURED boundary.
            assert engine._kill_switch.evaluate(
                daily_loss_fraction=0.011, now=NOW
            )["latched"] is True
            # ...and the latch lands in the engine status surface.
            assert engine._engine_snapshot()["kill_state"]["latched"] is True
        finally:
            engine.shutdown()

    def test_boot_with_injected_switch_ignores_thresholds_arg(self, tmp_path):
        """Injected switches keep their own thresholds (boot composes only
        when no switch was injected — test seams stay authoritative)."""
        injected = akill.KillSwitch(tmp_path / "kill_state.json")
        cfg = acp.AMEConfig(account_id=424242, mode="demo", log_dir=tmp_path / "logs")
        engine = ame.AMEEngine(
            cfg, session_layer=asl.MockSessionLayer(),
            kill_switch=injected,
            kill_switch_thresholds=KillSwitchThresholds(0.01, 0.02, 3),
        )
        try:
            assert engine.boot() == ame.EXIT_OK
            assert engine._kill_switch is injected
            assert engine._kill_switch.status()["latch_triggers"] == {
                "daily_loss_fraction": 0.027,
                "total_dd_fraction": 0.09,
                "consecutive_rejections": 5,
            }
        finally:
            engine.shutdown()


class TestMainWiring:
    _ARGV_BASE = [
        "--account", "424242", "--mode", "demo", "--mock", "--once",
        "--poll-interval", "0.05", "--heartbeat-interval", "0.2",
    ]

    def _status(self, tmp_path):
        return json.loads((tmp_path / "424242" / "status.json").read_text())

    def test_main_guardrails_arm_thresholds_end_to_end(self, tmp_path):
        path = _write_guardrails(tmp_path, ACCOUNT_TWO_ARMED)
        code = ame.main([*self._ARGV_BASE, "--log-dir", str(tmp_path),
                         "--guardrails", str(path)])
        assert code == ame.EXIT_OK
        assert self._status(tmp_path)["kill_state"]["latch_triggers"] == {
            "daily_loss_fraction": 0.027,
            "total_dd_fraction": 0.09,
            "consecutive_rejections": 5,
        }

    def test_main_configured_values_change_live_latch_boundary(self, tmp_path):
        """Prove config (not code defaults) drives the boundary: 1% daily."""
        path = _write_guardrails(
            tmp_path, {"daily_loss_fraction": 0.01, "total_dd_fraction": 0.02,
                       "consecutive_rejections": 3}
        )
        code = ame.main([*self._ARGV_BASE, "--log-dir", str(tmp_path),
                         "--guardrails", str(path)])
        assert code == ame.EXIT_OK
        assert self._status(tmp_path)["kill_state"]["latch_triggers"] == {
            "daily_loss_fraction": 0.01,
            "total_dd_fraction": 0.02,
            "consecutive_rejections": 3,
        }

    def test_main_missing_guardrails_defaults_clean(self, tmp_path):
        missing = tmp_path / "no" / "such" / "guardrails.yaml"
        code = ame.main([*self._ARGV_BASE, "--log-dir", str(tmp_path),
                         "--guardrails", str(missing)])
        assert code == ame.EXIT_OK
        assert self._status(tmp_path)["kill_state"]["latch_triggers"] == {
            "daily_loss_fraction": 0.027,
            "total_dd_fraction": 0.09,
            "consecutive_rejections": 5,
        }

    def test_main_invalid_guardrails_is_human_required(self, tmp_path):
        path = _write_guardrails(
            tmp_path, {"daily_loss_fraction": 1.5, "total_dd_fraction": 0.09,
                       "consecutive_rejections": 5}
        )
        code = ame.main([*self._ARGV_BASE, "--log-dir", str(tmp_path),
                         "--guardrails", str(path)])
        assert code == ame.EXIT_HUMAN_REQUIRED
        assert code == 2


# ---------------------------------------------------------------------------
# Never-apply holds post-move (AC3)
# ---------------------------------------------------------------------------


class TestNeverApplyPostMove:
    def test_watched_config_cannot_carry_kill_state_or_switch(self):
        """The apply gate still rejects kill-state keys (REQ AME-3 unchanged)."""
        with pytest.raises(aslots.NeverApplyReject):
            aslots.parse_slots_config(
                {"schema": aslots.SLOTS_SCHEMA,
                 "kill_state": {"latched": False}, "slots": []}
            )
        with pytest.raises(aslots.NeverApplyReject):
            aslots.parse_slots_config(
                {"schema": aslots.SLOTS_SCHEMA, "kill_switch": "clear", "slots": []}
            )
        # The REAL hot-apply path (SlotTable.apply_config) hits the same gate.
        with pytest.raises(aslots.NeverApplyReject):
            aslots.SlotTable().apply_config(
                {"schema": aslots.SLOTS_SCHEMA,
                 "kill_state": {"latched": False}, "slots": []}
            )

    def test_watched_config_cannot_carry_thresholds(self):
        """Threshold keys are not hot-apply fields either — unknown-key reject."""
        with pytest.raises(aslots.SlotConfigError):
            aslots.parse_slots_config(
                {"schema": aslots.SLOTS_SCHEMA,
                 "kill_switch_thresholds": {"daily_loss_fraction": 0.99},
                 "slots": []}
            )

    def test_hot_apply_never_retunes_a_live_switch(self, tmp_path):
        """Slot params are opaque to the risk core: an apply that carries
        threshold-looking params cannot move a configured kill switch."""
        thresholds = KillSwitchThresholds(
            daily_loss_fraction=0.01, total_dd_fraction=0.02, consecutive_rejections=3
        )
        kill = akill.KillSwitch(tmp_path / "kill_state.json", thresholds=thresholds)
        kill.load(now=NOW)
        # A legal hot apply whose slot params LOOK like threshold overrides.
        aslots.SlotTable().apply_config(
            {"schema": aslots.SLOTS_SCHEMA,
             "slots": [{"slot_id": "s1", "symbol": "EURUSD", "timeframe": 5,
                        "strategy": "grid",
                        "params": {"daily_loss_fraction": 0.99,
                                   "consecutive_rejections": 1,
                                   "latch": False}}]}
        )
        # The switch is untouched: same thresholds, same boundaries.
        assert kill.status()["latch_triggers"] == {
            "daily_loss_fraction": 0.01,
            "total_dd_fraction": 0.02,
            "consecutive_rejections": 3,
        }
        assert kill.evaluate(daily_loss_fraction=0.0105, now=NOW)["latched"] is True

    def test_thresholds_immutable_after_construction(self):
        """Frozen config = structural boot-time-only guarantee."""
        thresholds = KillSwitchThresholds()
        with pytest.raises(Exception):
            thresholds.consecutive_rejections = 1

    def test_latch_persists_across_restart_with_configured_thresholds(self, tmp_path):
        thresholds = KillSwitchThresholds(0.01, 0.02, 3)
        kill = akill.KillSwitch(tmp_path / "kill_state.json", thresholds=thresholds)
        kill.load(now=NOW)
        kill.evaluate(daily_loss_fraction=0.0105, now=NOW)
        assert kill.latched is True
        # Restart (new instance, same boot config): still latched.
        reborn = akill.KillSwitch(tmp_path / "kill_state.json", thresholds=thresholds)
        assert reborn.load(now=NOW)["latched"] is True
        # Restart with DIFFERENT (looser) boot thresholds: latch is persisted
        # STATE and does not depend on the threshold config — still latched.
        looser = akill.KillSwitch(
            tmp_path / "kill_state.json", thresholds=KillSwitchThresholds(0.5, 0.9, 50)
        )
        assert looser.load(now=NOW)["latched"] is True

    def test_corrupt_kill_state_loads_latched_with_configured_thresholds(self, tmp_path):
        (tmp_path / "kill_state.json").write_text("{broken", encoding="utf-8")
        kill = akill.KillSwitch(
            tmp_path / "kill_state.json",
            journal=None,
            thresholds=KillSwitchThresholds(0.01, 0.02, 3),
        )
        status = kill.load(now=NOW)
        assert status["latched"] is True
        assert "corrupt" in status["reason"]

    def test_clear_stays_human_only(self, tmp_path):
        kill = akill.KillSwitch(
            tmp_path / "kill_state.json",
            thresholds=KillSwitchThresholds(0.01, 0.02, 3),
        )
        kill.load(now=NOW)
        kill.evaluate(daily_loss_fraction=0.02, now=NOW)
        assert kill.latched is True
        # No implicit actor: a blank/whitespace actor id is a loud reject.
        with pytest.raises(ValueError, match="human actor"):
            kill.clear(cleared_by="   ")
        # Below-threshold evaluate never unlatches; only the explicit human
        # clear() does (engine CLI --clear-kill-switch is its only caller).
        assert kill.evaluate(daily_loss_fraction=0.0001, now=NOW)["latched"] is True
        assert kill.clear(cleared_by="operator:cli", now=NOW)["latched"] is False
