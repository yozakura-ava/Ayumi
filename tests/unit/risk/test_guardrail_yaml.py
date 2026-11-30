"""Unit tests for :mod:`risk.guardrail_yaml` — per-account yaml surface (B1).
Card 5e553ef7 (sprint 2026-11-26-ava-ftmo-dreaming P3, parent 711813af).
Closes profile §3.5 flag B1 from
``data/reports/ftmo-safeguard-profile-2026-11-26.md``.

Acceptance criteria covered:

* AC1 — every GuardrailConfig field overridable from
  ``config/engines/<account>/guardrails.yaml``; absent file/keys → current
  defaults (backward compat).  Example yaml exercised via tmp_path; NO
  sample file committed.
* AC2 — loader preserves ``GuardrailConfig.__post_init__`` invariants:
  invalid yaml/values fail LOUD, never silently clamped.
* AC3 — each field flips from yaml, and the account-two armed values from
  the profile (S3-soft 1.5%/2.5%, S4 8%, S7, S8 0.5%) load intact.
* AC4 — documents the 12-profile-safeguard per-account config surface map
  (S1/S11 boot+shared infra; S3-hard/S5/S8 LOCKED-by-design per §3.4;
  others yaml) — this card + B2 together carry parent AC1.
* AC5 — FTMO hard caps stay module constants (rejected as unknown keys);
  kill-switch thresholds untouched (B2's scope); watched manifest stays
  slots-only.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from risk.engine import (
    FTMO_DAILY_DD_LIMIT_PCT,
    FTMO_TOTAL_DD_LIMIT_PCT,
    GuardrailConfig,
    OrderRequest,
    build_guardrail_from_account_yaml,
)

from tests.fixtures.synthetic_ids import SYNTHETIC_ACCOUNT_A, SYNTHETIC_ACCOUNT_B, SYNTHETIC_ACCOUNT_C  # noqa: F401 (synthetic namespace, card 62fd6b7c)
ACCT_SLOT_A = int(SYNTHETIC_ACCOUNT_A)  # fake test id (card b3a20b79: real numbers never in tracked files)
from risk.guardrail_yaml import (

    GUARDRAIL_YAML_FIELDS,
    guardrails_yaml_path,
    load_guardrail_config,
    load_guardrail_overrides,
)

# ─────────────────────────────────────────────────────────────────────────────
# AC4 — 12-profile-safeguard per-account config surface map
# (profile §2 rows S1–S12 + §3 surface mapping + §3.4 LOCKED list).
# This card (B1) carries the GuardrailConfig yaml fields; B2 (kill-switch
# thresholds) is a separate card — together they carry parent AC1.
# ─────────────────────────────────────────────────────────────────────────────
SAFEGUARD_CONFIG_SURFACE: dict[str, dict[str, str]] = {
    "S1": {
        "safeguard": "circuit breaker (feed/reconnect)",
        "surface": "boot+shared infra",
        "detail": "session_owner/connection_manager/reconnect_strategy; fail-closed, "
        "outage-proven (incident beaea2e7 2026-11-25); no per-account key needed",
    },
    "S2": {
        "safeguard": "KillSwitch (latching, posture A)",
        "surface": "boot wiring; thresholds are code constants — B2's scope, NOT this card",
        "detail": "ame_kill_switch.py module constants (~L30-46, 2.7%/9%/5-rejections); "
        "armed via boot-time ame_engine kill_switch= wiring; never a watched-config "
        "field (REQ AME-3)",
    },
    "S3": {
        "safeguard": "daily-loss limit",
        "surface": "hard cap LOCKED-by-design; soft gates yaml (this card)",
        "detail": "FTMO_DAILY_DD_LIMIT_PCT=0.03 LOCKED in ftmo_params.py (§3.4); soft "
        "scale 1.5% → daily_dd_scale_threshold, block 2.5% → daily_dd_stop_threshold "
        "loadable per account (account-two armed values)",
    },
    "S4": {
        "safeguard": "max drawdown",
        "surface": "yaml (this card) + FTMOGuard ctor flag",
        "detail": "total_dd_stop_threshold=0.08 (8% block + CRITICAL) loads per account; "
        "FTMOGuard DD_REDUCE/DD_FREEZE via trailing_dd=True ctor flag; watched manifest "
        "carries slots only",
    },
    "S5": {
        "safeguard": "trailing Max-Loss floor (FTMO EOD trailing)",
        "surface": "LOCKED-by-design",
        "detail": "floor params LOCKED in ftmo_params.py (§3.4); trailing via "
        "trailing_dd=True ctor flag; no yaml key",
    },
    "S6": {
        "safeguard": "trade-count / day cap",
        "surface": "yaml (existing runner family key)",
        "detail": "yaml max_trades_per_day per runner family; spec R1=4 vs "
        "ftmo_params=10 divergence tracked as §3.5 flag B4",
    },
    "S7": {
        "safeguard": "concurrent-position cap",
        "surface": "yaml (this card)",
        "detail": "max_concurrent_positions loads per account (profile §2 S7: 2 AME / "
        "3 GuardrailConfig-FTMOGuard default)",
    },
    "S8": {
        "safeguard": "risk per trade",
        "surface": "baseline LOCKED-by-design; engine mirror yaml (this card)",
        "detail": "FTMO_RISK_PER_TRADE_PCT=0.005 LOCKED in ftmo_params.py (§3.4); "
        "GuardrailConfig.per_trade_risk_pct engine mirror loads per account "
        "(account-two armed 0.5%)",
    },
    "S9": {
        "safeguard": "best-day / consistency buffer",
        "surface": "yaml (existing strategies.yaml key) or constant",
        "detail": "strategies.yaml forward_test.ftmo.best_day_enforce_pct; else "
        "ftmo_params constant 0.40",
    },
    "S10": {
        "safeguard": "news blackout",
        "surface": "yaml (§3.5 flag B3 — no loader yet)",
        "detail": "BlackoutWindow + add_blackout exist; calendar-fed yaml loader is B3; "
        "needed only at FTMO Account phase (T1: no news restriction during Challenge)",
    },
    "S11": {
        "safeguard": "server-side SLs / naked-position watchdog",
        "surface": "boot+shared infra",
        "detail": "already deployed (naked=0 proven across outage + both restarts); "
        "per-account telemetry keyed by account id; no config flip",
    },
    "S12": {
        "safeguard": "sizing gate",
        "surface": "yaml (existing)",
        "detail": "config/engines/<account>/symbol-lot-sizes.yaml ground-truth volumes; "
        "vol-scale capped by S8/S6/S7",
    },
}


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────
def _write_guardrails(root: Path, account: str, body: str) -> Path:
    acct_dir = root / "engines" / account
    acct_dir.mkdir(parents=True, exist_ok=True)
    path = acct_dir / "guardrails.yaml"
    path.write_text(body, encoding="utf-8")
    return path


@pytest.fixture()
def config_root(tmp_path: Path) -> Path:
    return tmp_path


# ─────────────────────────────────────────────────────────────────────────────
# AC1 — absent file/keys → current defaults (backward compat)
# ─────────────────────────────────────────────────────────────────────────────
class TestAbsentSurfaceDefaults:
    def test_absent_file_returns_exact_defaults(self, config_root: Path):
        cfg = load_guardrail_config("ACCT_SLOT_A", config_root)
        assert cfg == GuardrailConfig()

    def test_absent_file_overrides_empty(self, config_root: Path):
        assert load_guardrail_overrides("ACCT_SLOT_A", config_root) == {}

    def test_empty_yaml_file_returns_defaults(self, config_root: Path):
        _write_guardrails(config_root, "ACCT_SLOT_A", "# comments only, no keys\n")
        assert load_guardrail_config("ACCT_SLOT_A", config_root) == GuardrailConfig()

    def test_partial_file_overrides_only_present_keys(self, config_root: Path):
        _write_guardrails(config_root, "ACCT_SLOT_A", "per_trade_risk_pct: 0.004\n")
        cfg = load_guardrail_config("ACCT_SLOT_A", config_root)
        assert cfg.per_trade_risk_pct == 0.004
        # The other five fields stay at current defaults.
        defaults = GuardrailConfig()
        assert cfg.max_concurrent_positions == defaults.max_concurrent_positions
        assert cfg.slippage_threshold_pips == defaults.slippage_threshold_pips
        assert cfg.daily_dd_scale_threshold == defaults.daily_dd_scale_threshold
        assert cfg.daily_dd_stop_threshold == defaults.daily_dd_stop_threshold
        assert cfg.total_dd_stop_threshold == defaults.total_dd_stop_threshold

    def test_engine_default_path_untouched_without_yaml(self, config_root: Path):
        engine = build_guardrail_from_account_yaml("ACCT_SLOT_A", 10_000.0, config_root)
        assert engine.config == GuardrailConfig()


# ─────────────────────────────────────────────────────────────────────────────
# AC3 — EACH field flips from yaml
# ─────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    ("key", "yaml_value"),
    [
        ("max_concurrent_positions", 5),  # default 3
        ("per_trade_risk_pct", 0.004),  # default 0.005
        ("slippage_threshold_pips", 2.0),  # default 3.0
        ("daily_dd_scale_threshold", 0.01),  # default 0.015 (< stop 0.025 ✓)
        ("daily_dd_stop_threshold", 0.02),  # default 0.025 (> scale 0.015 ✓)
        ("total_dd_stop_threshold", 0.07),  # default 0.08 (≤ FTMO 0.10 ✓)
    ],
)
def test_each_field_flips_from_yaml(
    config_root: Path, key: str, yaml_value: int | float
):
    _write_guardrails(config_root, "ACCT_SLOT_A", f"{key}: {yaml_value}\n")
    cfg = load_guardrail_config("ACCT_SLOT_A", config_root)
    loaded = getattr(cfg, key)
    assert loaded == yaml_value
    assert loaded != getattr(GuardrailConfig(), key)  # genuinely flipped, not the default


# ─────────────────────────────────────────────────────────────────────────────
# AC3 — account-two armed values from the profile load intact
# (profile §2: S3-soft scale 50% at 1.5% / block entries at 2.5%;
#  S4 block + CRITICAL at 8%; S7 cap 3 (GuardrailConfig side); S8 0.5%)
# ─────────────────────────────────────────────────────────────────────────────
ACCOUNT_TWO_ARMED_PROFILE_YAML = """\
# Account-two (FTMO, ARMED) guardrails — values per
# data/reports/ftmo-safeguard-profile-2026-11-26.md §2 rows S3/S4/S7/S8.
max_concurrent_positions: 3     # S7 (GuardrailConfig side of the 2-AME cap)
per_trade_risk_pct: 0.005       # S8: 0.5% of baseline
slippage_threshold_pips: 3.0
daily_dd_scale_threshold: 0.015  # S3-soft: scale 50% at 1.5%
daily_dd_stop_threshold: 0.025   # S3-soft: block entries at 2.5%
total_dd_stop_threshold: 0.08    # S4: block + CRITICAL at 8%
"""


class TestAccountTwoArmedProfile:
    def test_armed_values_load_intact(self, config_root: Path):
        _write_guardrails(config_root, "acct2", ACCOUNT_TWO_ARMED_PROFILE_YAML)
        cfg = load_guardrail_config("acct2", config_root)
        assert cfg.max_concurrent_positions == 3  # S7
        assert cfg.per_trade_risk_pct == 0.005  # S8
        assert cfg.slippage_threshold_pips == 3.0
        assert cfg.daily_dd_scale_threshold == 0.015  # S3-soft scale
        assert cfg.daily_dd_stop_threshold == 0.025  # S3-soft block
        assert cfg.total_dd_stop_threshold == 0.08  # S4

    def test_armed_values_arm_the_engine(self, config_root: Path):
        _write_guardrails(config_root, "acct2", ACCOUNT_TWO_ARMED_PROFILE_YAML)
        engine = build_guardrail_from_account_yaml("acct2", 10_000.0, config_root)
        assert engine.config.daily_dd_scale_threshold == 0.015
        assert engine.config.daily_dd_stop_threshold == 0.025
        assert engine.config.total_dd_stop_threshold == 0.08

    def test_yaml_flipped_cap_blocks_live_order(self, config_root: Path):
        # Flip S7 cap 3 → 2 via yaml; the third order must be blocked live.
        _write_guardrails(config_root, "acct2", "max_concurrent_positions: 2\n")
        engine = build_guardrail_from_account_yaml("acct2", 10_000.0, config_root)
        order = OrderRequest(
            symbol="EURUSD",
            side="buy",
            size=0.1,
            entry_price=1.1000,
            stop_loss_price=1.0950,
            risk_amount_usd=30.0,
            estimated_slippage_pips=1.0,
        )
        engine.register_open_position()
        engine.register_open_position()
        allowed, reason, _ = engine.check_order(order)
        assert allowed is False
        assert "max_concurrent" in reason.lower()

    def test_yaml_flipped_daily_stop_blocks_live_order(self, config_root: Path):
        # Flip S3-soft block 2.5% → 2.0% via yaml; a 2.1% daily loss must block.
        _write_guardrails(config_root, "acct2", "daily_dd_stop_threshold: 0.02\n")
        engine = build_guardrail_from_account_yaml("acct2", 10_000.0, config_root)
        engine._daily_pnl = -210.0  # 2.1% of $10K — over the yaml-armed 2.0% stop
        order = OrderRequest(
            symbol="EURUSD",
            side="buy",
            size=0.1,
            entry_price=1.1000,
            stop_loss_price=1.0950,
            risk_amount_usd=30.0,
            estimated_slippage_pips=1.0,
        )
        allowed, reason, _ = engine.check_order(order)
        assert allowed is False
        assert "daily" in reason.lower()


# ─────────────────────────────────────────────────────────────────────────────
# AC2 — fail loud, never silently clamp
# ─────────────────────────────────────────────────────────────────────────────
class TestFailLoud:
    def test_per_trade_risk_above_cap_raises_not_clamps(self, config_root: Path):
        _write_guardrails(config_root, "ACCT_SLOT_A", "per_trade_risk_pct: 1.5\n")
        with pytest.raises(ValueError, match="per_trade_risk_pct"):
            load_guardrail_config("ACCT_SLOT_A", config_root)

    def test_scale_must_stay_below_stop_raises(self, config_root: Path):
        _write_guardrails(
            config_root,
            "ACCT_SLOT_A",
            "daily_dd_scale_threshold: 0.03\n",  # > default stop 0.025
        )
        with pytest.raises(ValueError, match="daily_dd_scale_threshold"):
            load_guardrail_config("ACCT_SLOT_A", config_root)

    def test_daily_stop_above_locked_ftmo_cap_raises(self, config_root: Path):
        _write_guardrails(config_root, "ACCT_SLOT_A", "daily_dd_stop_threshold: 0.035\n")
        with pytest.raises(ValueError, match="daily_dd_stop_threshold"):
            load_guardrail_config("ACCT_SLOT_A", config_root)

    def test_total_stop_above_locked_ftmo_cap_raises(self, config_root: Path):
        _write_guardrails(config_root, "ACCT_SLOT_A", "total_dd_stop_threshold: 0.12\n")
        with pytest.raises(ValueError, match="total_dd_stop_threshold"):
            load_guardrail_config("ACCT_SLOT_A", config_root)

    def test_malformed_yaml_raises(self, config_root: Path):
        _write_guardrails(config_root, "ACCT_SLOT_A", "per_trade_risk_pct: [unclosed\n")
        with pytest.raises(ValueError, match="invalid yaml"):
            load_guardrail_config("ACCT_SLOT_A", config_root)

    def test_non_mapping_document_raises(self, config_root: Path):
        _write_guardrails(config_root, "ACCT_SLOT_A", "- a\n- b\n")
        with pytest.raises(ValueError, match="expected a mapping"):
            load_guardrail_config("ACCT_SLOT_A", config_root)

    def test_misspelled_key_fails_loud_not_silent_noop(self, config_root: Path):
        # Typo'd key must NOT be silently ignored at the default.
        _write_guardrails(config_root, "ACCT_SLOT_A", "per_trade_risk: 0.004\n")
        with pytest.raises(ValueError, match="unknown guardrail key"):
            load_guardrail_config("ACCT_SLOT_A", config_root)

    @pytest.mark.parametrize(
        "snippet",
        [
            "max_concurrent_positions: 2.5\n",  # float for an int field
            "max_concurrent_positions: true\n",  # bool is not a count
            'per_trade_risk_pct: "0.005"\n',  # quoted string, not a number
            "slippage_threshold_pips: null\n",  # explicit null
        ],
    )
    def test_wrong_types_fail_loud(self, config_root: Path, snippet: str):
        _write_guardrails(config_root, "ACCT_SLOT_A", snippet)
        key = snippet.split(":")[0]
        with pytest.raises(ValueError, match=key):
            load_guardrail_config("ACCT_SLOT_A", config_root)


# ─────────────────────────────────────────────────────────────────────────────
# AC5 — FTMO hard caps are NOT a yaml surface; boundaries intact
# ─────────────────────────────────────────────────────────────────────────────
class TestDesignGuardrails:
    def test_hard_cap_keys_rejected_and_constants_unchanged(self, config_root: Path):
        _write_guardrails(
            config_root,
            "ACCT_SLOT_A",
            "ftmo_daily_dd_limit_pct: 0.05\nftmo_total_dd_limit_pct: 0.20\n",
        )
        with pytest.raises(ValueError, match="unknown guardrail key"):
            load_guardrail_config("ACCT_SLOT_A", config_root)
        # The LOCKED constants are untouched by any yaml attempt.
        assert FTMO_DAILY_DD_LIMIT_PCT == 0.03
        assert FTMO_TOTAL_DD_LIMIT_PCT == 0.10

    def test_engine_keeps_locked_limits_when_built_from_yaml(self, config_root: Path):
        _write_guardrails(
            config_root,
            "acct2",
            "daily_dd_stop_threshold: 0.02\ntotal_dd_stop_threshold: 0.07\n",
        )
        engine = build_guardrail_from_account_yaml("acct2", 10_000.0, config_root)
        assert engine.daily_dd_limit_pct == FTMO_DAILY_DD_LIMIT_PCT
        assert engine.total_dd_limit_pct == FTMO_TOTAL_DD_LIMIT_PCT

    def test_loader_does_not_touch_kill_switch_or_watched_manifest(self):
        # AC5 boundary: kill-switch thresholds are B2's scope; the watched
        # manifest stays slots-only (ame_config_watcher).  The B1 loader
        # must not IMPORT either module (docstring mentions are fine).
        import ast

        import risk.guardrail_yaml as mod

        tree = ast.parse(Path(mod.__file__).read_text(encoding="utf-8"))
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module)
        for banned in (
            "ame_kill_switch",
            "risk.ame_kill_switch",
            "forex_bot.ame_kill_switch",
            "ame_config_watcher",
            "risk.ame_config_watcher",
            "forex_bot.ame_config_watcher",
        ):
            assert banned not in imported


# ─────────────────────────────────────────────────────────────────────────────
# AC4 — the documented 12-safeguard map itself
# ─────────────────────────────────────────────────────────────────────────────
class TestSafeguardSurfaceMap:
    def test_map_covers_all_twelve_safeguards(self):
        assert len(SAFEGUARD_CONFIG_SURFACE) == 12
        assert set(SAFEGUARD_CONFIG_SURFACE) == {f"S{i}" for i in range(1, 13)}

    def test_boot_and_shared_infra_rows(self):
        # S1/S11: boot + shared infra, no per-account config flip.
        assert SAFEGUARD_CONFIG_SURFACE["S1"]["surface"] == "boot+shared infra"
        assert SAFEGUARD_CONFIG_SURFACE["S11"]["surface"] == "boot+shared infra"

    def test_locked_by_design_rows_match_profile_3_4(self):
        # S3-hard / S5 / S8-baseline: LOCKED-by-design per profile §3.4.
        assert "LOCKED-by-design" in SAFEGUARD_CONFIG_SURFACE["S3"]["surface"]
        assert SAFEGUARD_CONFIG_SURFACE["S5"]["surface"] == "LOCKED-by-design"
        assert "LOCKED-by-design" in SAFEGUARD_CONFIG_SURFACE["S8"]["surface"]

    def test_yaml_rows_and_b_flags(self):
        # This card's yaml fields: S3-soft, S4, S7, S8-engine-mirror.
        for sid in ("S3", "S4", "S7", "S8"):
            assert "yaml (this card)" in SAFEGUARD_CONFIG_SURFACE[sid]["surface"]
        assert SAFEGUARD_CONFIG_SURFACE["S2"]["surface"].startswith("boot wiring")
        assert "B2" in SAFEGUARD_CONFIG_SURFACE["S2"]["surface"]
        assert "B3" in SAFEGUARD_CONFIG_SURFACE["S10"]["surface"]
        for sid in ("S6", "S9", "S12"):
            assert "yaml" in SAFEGUARD_CONFIG_SURFACE[sid]["surface"]

    def test_card_yaml_fields_are_exactly_the_loader_fields(self):
        # The GuardrailConfig keys this card loads are exactly the six
        # GUARDRAIL_YAML_FIELDS — no more, no less.
        assert set(GUARDRAIL_YAML_FIELDS) == {
            "max_concurrent_positions",
            "per_trade_risk_pct",
            "slippage_threshold_pips",
            "daily_dd_scale_threshold",
            "daily_dd_stop_threshold",
            "total_dd_stop_threshold",
        }


# ─────────────────────────────────────────────────────────────────────────────
# Path family — config/engines/<account>/guardrails.yaml
# ─────────────────────────────────────────────────────────────────────────────
class TestPathFamily:
    def test_int_account_id_resolves_engines_dir(self, tmp_path: Path):
        # account ids are bare dir names; non-slot numeric ids stringify (card b3a20b79)
        path = guardrails_yaml_path(ACCT_SLOT_A, tmp_path)
        assert path == tmp_path / "engines" / str(ACCT_SLOT_A) / "guardrails.yaml"

    def test_default_root_is_repo_config_dir(self):
        path = guardrails_yaml_path("ACCT_SLOT_A")
        assert path.name == "guardrails.yaml"
        assert path.parent.parts[-3:] == ("config", "engines", "ACCT_SLOT_A")

    @pytest.mark.parametrize("bad", ["", ".", "..", "../escape", "a/b", "a\\b"])
    def test_path_traversal_rejected(self, tmp_path: Path, bad: str):
        with pytest.raises(ValueError, match="bare directory name"):
            guardrails_yaml_path(bad, tmp_path)
