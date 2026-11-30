#!/usr/bin/env python3
"""Unit tests for FTMO broker validation script.

Tests the statistics, parsing, and event-detection logic
without requiring a broker connection.
"""

import asyncio
import importlib.util
import os
import sys
from pathlib import Path

# Add scripts dir to path
from tests.fixtures.synthetic_ids import SYNTHETIC_ACCOUNT_A, SYNTHETIC_ACCOUNT_B, SYNTHETIC_ACCOUNT_C  # noqa: F401 (synthetic namespace, card 62fd6b7c)
SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import pytest
from ftmo_broker_validation import (
    CONDITIONS,
    DEFAULT_FTMO_STORE,
    OrderRecord,
    REQUIRED_FEED_SEAMS,
    SpreadSample,
    _classify_trigger,
    _dry_run_orders,
    _dry_run_spreads,
    _parse_ts,
    _percentile,
    _rule1_gate,
    CredentialsNotAvailable,
    calculate_slippage_distribution,
    calculate_spread_stats,
    detect_spread_events,
    load_ftmo_credentials,
    run_validation,
    validate_live_seams,
)
from ftmo_broker_validation import FTMOBrokerSession

ACCT_SLOT_A = int(SYNTHETIC_ACCOUNT_A)  # fake test id (card b3a20b79: real numbers never in tracked files)
ACCT_SLOT_B = int(SYNTHETIC_ACCOUNT_B)  # fake test id
ACCT_SLOT_C = int(SYNTHETIC_ACCOUNT_C)  # fake test id (card 62fd6b7c namespace)

# Module object (not just the imported names) — needed to monkeypatch
# module globals like _broker_status_probe / validate_live_seams / RESULTS_FILE.
ftmo_mod = sys.modules["ftmo_broker_validation"]

# ─── Fixtures ────────────────────────────────────────────────────────


@pytest.fixture
def sample_orders():
    """Realistic order records across 2 pairs and 2 conditions."""
    return [
        OrderRecord(
            "2026-07-31T10:00:00Z",
            "EURUSD",
            "low_volatility",
            "buy",
            1.0850,
            1.0851,
            1.0,
            0.5,
            0.01,
            45.0,
            "filled",
        ),
        OrderRecord(
            "2026-07-31T10:00:01Z",
            "EURUSD",
            "low_volatility",
            "sell",
            1.0850,
            1.0849,
            1.0,
            0.5,
            0.01,
            52.0,
            "filled",
        ),
        OrderRecord(
            "2026-07-31T10:00:02Z",
            "EURUSD",
            "low_volatility",
            "buy",
            1.0850,
            1.0853,
            3.0,
            0.6,
            0.01,
            48.0,
            "filled",
        ),
        OrderRecord(
            "2026-07-31T10:00:03Z",
            "EURUSD",
            "news",
            "buy",
            1.0850,
            1.0858,
            8.0,
            3.0,
            0.01,
            120.0,
            "filled",
        ),
        OrderRecord(
            "2026-07-31T10:00:04Z",
            "GBPUSD",
            "low_volatility",
            "buy",
            1.2720,
            1.2722,
            2.0,
            0.8,
            0.01,
            55.0,
            "filled",
        ),
        OrderRecord(
            "2026-07-31T10:00:05Z",
            "GBPUSD",
            "news",
            "sell",
            1.2720,
            1.2720,
            0.0,
            4.0,
            0.01,
            200.0,
            "rejected",
        ),
        OrderRecord(
            "2026-07-31T10:00:06Z",
            "GBPUSD",
            "news",
            "buy",
            1.2720,
            1.2730,
            10.0,
            4.5,
            0.01,
            95.0,
            "filled",
        ),
    ]


@pytest.fixture
def sample_spreads():
    """Spread samples with a widening event for EURUSD."""
    samples = []
    # 10 normal samples
    for i in range(10):
        samples.append(
            SpreadSample(
                f"2026-07-31T10:00:{i:02d}Z",
                "EURUSD",
                "low_volatility",
                1.0849,
                1.0851,
                0.5,
            )
        )
    # 5 spiked samples (widening event)
    for i in range(10, 15):
        samples.append(
            SpreadSample(
                f"2026-07-31T10:00:{i:02d}Z",
                "EURUSD",
                "news",
                1.0840,
                1.0860,
                2.0,  # 4x baseline
            )
        )
    # 5 normal again
    for i in range(15, 20):
        samples.append(
            SpreadSample(
                f"2026-07-31T10:00:{i:02d}Z",
                "EURUSD",
                "low_volatility",
                1.0849,
                1.0851,
                0.5,
            )
        )
    return samples


# ─── Slippage distribution tests ─────────────────────────────────────


class TestSlippageDistribution:
    def test_per_pair_grouping(self, sample_orders):
        stats = calculate_slippage_distribution(sample_orders)
        assert "EURUSD" in stats
        assert "GBPUSD" in stats

    def test_eurusd_stats(self, sample_orders):
        stats = calculate_slippage_distribution(sample_orders)
        eur = stats["EURUSD"]
        # EURUSD filled orders: slips = [1.0, 1.0, 3.0, 8.0]
        assert eur["count"] == 4
        assert eur["min"] == 1.0
        assert eur["max"] == 8.0
        assert eur["mean"] == pytest.approx(3.25, abs=0.01)

    def test_gbpusd_excludes_rejected(self, sample_orders):
        stats = calculate_slippage_distribution(sample_orders)
        gbp = stats["GBPUSD"]
        # GBPUSD filled: [2.0, 10.0] — rejected order excluded
        assert gbp["count"] == 2

    def test_median_calculation(self, sample_orders):
        stats = calculate_slippage_distribution(sample_orders)
        # EURUSD slips sorted: [1.0, 1.0, 3.0, 8.0] → median = (1.0+3.0)/2 = 2.0
        assert stats["EURUSD"]["median"] == pytest.approx(2.0, abs=0.01)

    def test_empty_orders(self):
        stats = calculate_slippage_distribution([])
        assert stats == {}

    def test_all_rejected(self):
        orders = [
            OrderRecord(
                "2026-07-31T10:00:00Z",
                "EURUSD",
                "news",
                "buy",
                1.0,
                0.0,
                0.0,
                1.0,
                0.01,
                50.0,
                "rejected",
            ),
        ]
        stats = calculate_slippage_distribution(orders)
        assert stats == {}

    def test_p95_p99_present(self, sample_orders):
        stats = calculate_slippage_distribution(sample_orders)
        for pair, s in stats.items():  # noqa: B007
            assert "p95" in s
            assert "p99" in s
            assert s["p95"] >= s["median"]
            assert s["p99"] >= s["p95"]


# ─── Spread stats tests ──────────────────────────────────────────────


class TestSpreadStats:
    def test_basic_stats(self, sample_spreads):
        stats = calculate_spread_stats(sample_spreads)
        assert "EURUSD" in stats
        assert stats["EURUSD"]["count"] == 20

    def test_min_max(self, sample_spreads):
        stats = calculate_spread_stats(sample_spreads)
        assert stats["EURUSD"]["min"] == 0.5
        assert stats["EURUSD"]["max"] == 2.0

    def test_empty_samples(self):
        stats = calculate_spread_stats([])
        assert stats == {}


# ─── Spread event detection tests ────────────────────────────────────


class TestSpreadEventDetection:
    def test_detects_widening(self, sample_spreads):
        events = detect_spread_events(sample_spreads, widening_threshold=2.0)
        assert len(events) >= 1
        event = events[0]
        assert event.pair == "EURUSD"
        assert event.peak_spread_pips >= 2.0
        assert event.baseline_spread_pips == 0.5
        assert event.widening_factor >= 4.0

    def test_no_events_below_threshold(self, sample_spreads):
        # With threshold 10x, the 4x spike won't trigger
        events = detect_spread_events(sample_spreads, widening_threshold=10.0)
        assert len(events) == 0

    def test_too_short_duration(self, sample_spreads):
        # 1-second minimum but our spike lasts 5 seconds, so it should still trigger
        events = detect_spread_events(sample_spreads, min_duration_seconds=3.0)
        assert len(events) >= 1

    def test_empty_samples(self):
        events = detect_spread_events([])
        assert events == []

    def test_insufficient_samples(self):
        """Fewer than 3 samples should return no events."""
        samples = [
            SpreadSample("2026-07-31T10:00:00Z", "EURUSD", "news", 1.0, 1.1, 1.0),
            SpreadSample("2026-07-31T10:00:01Z", "EURUSD", "news", 1.0, 1.1, 1.0),
        ]
        events = detect_spread_events(samples)
        assert events == []


# ─── Utility function tests ──────────────────────────────────────────


class TestPercentile:
    def test_single_value(self):
        assert _percentile([5.0], 95) == 5.0

    def test_known_values(self):
        data = [1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0, 10.0]
        assert _percentile(data, 50) == pytest.approx(5.0, abs=0.5)
        assert _percentile(data, 95) == pytest.approx(10.0, abs=0.5)
        assert _percentile(data, 0) == 1.0

    def test_empty(self):
        assert _percentile([], 95) == 0.0


class TestParseTs:
    def test_iso_with_z(self):
        ts = "2026-07-31T10:00:00Z"
        result = _parse_ts(ts)
        assert result.year == 2026
        assert result.month == 7
        assert result.day == 31

    def test_iso_with_offset(self):
        ts = "2026-07-31T10:00:00+00:00"
        result = _parse_ts(ts)
        assert result.year == 2026

    def test_invalid_fallback(self):
        result = _parse_ts("not-a-timestamp")
        # Falls back to now() — just verify it returns a datetime
        from datetime import datetime

        assert isinstance(result, datetime)


class TestClassifyTrigger:
    def test_news(self):
        assert _classify_trigger("news") == "news"

    def test_session_open(self):
        assert _classify_trigger("session_open") == "session_transition"

    def test_session_close(self):
        assert _classify_trigger("session_close") == "session_transition"

    def test_unknown(self):
        assert _classify_trigger("low_volatility") == "unknown"


# ─── Dry-run generation tests ────────────────────────────────────────


class TestDryRunGeneration:
    def test_orders_count(self):
        pairs = ["EURUSD", "GBPUSD"]
        conditions = ["low_volatility", "news"]
        orders = _dry_run_orders(pairs, conditions, orders_per_condition=20)
        assert len(orders) == 40  # 20 per condition × 2 conditions

    def test_orders_have_valid_status(self):
        orders = _dry_run_orders(["EURUSD"], ["low_volatility"], 10)
        valid_statuses = {"filled", "rejected", "requoted", "partial_fill"}
        for o in orders:
            assert o.status in valid_statuses

    def test_orders_deterministic(self):
        """Same seed should produce same output."""
        o1 = _dry_run_orders(["EURUSD"], ["low_volatility"], 5)
        o2 = _dry_run_orders(["EURUSD"], ["low_volatility"], 5)
        assert len(o1) == len(o2)
        for a, b in zip(o1, o2):  # noqa: B905
            assert a.slippage_pips == b.slippage_pips
            assert a.fill_price == b.fill_price

    def test_spread_samples_count(self):
        samples = _dry_run_spreads(["EURUSD", "GBPUSD"], ["low_volatility"], 10)
        assert len(samples) == 20  # 10 per pair × 2 pairs

    def test_spread_samples_valid(self):
        samples = _dry_run_spreads(["EURUSD"], ["news"], 5)
        for s in samples:
            assert s.pair == "EURUSD"
            assert s.bid < s.ask  # Bid always below ask
            assert s.spread_pips > 0


# ─── Conditions definition tests ─────────────────────────────────────


class TestConditionsConfig:
    def test_all_conditions_have_expected_keys(self):
        for name, cond in CONDITIONS.items():  # noqa: B007
            assert "description" in cond
            assert "sessions" in cond
            assert "expected_spread_pips" in cond

    def test_expected_spread_pairs_consistent(self):
        """Each condition should have spread data for common pairs."""
        for name, cond in CONDITIONS.items():  # noqa: B007
            # At least EURUSD should be in every condition
            assert "EURUSD" in cond["expected_spread_pips"]


# ─── Card 25030c8e — store loader / RULE #1 gate / seam preflight ────

FTMO_STORE_KEYS = (
    "FTMO_CTRADER_CLIENT_ID",
    "FTMO_CTRADER_CLIENT_SECRET",
    "FTMO_CTRADER_ACCESS_TOKEN",
    "FTMO_CTRADER_REFRESH_TOKEN",
    "FTMO_CTRADER_ACCOUNT_ID",
)
# Fixture-only secret (tmp_path stores in this file NEVER touch a real
# credential store) — every raised message below is asserted free of it.
FIXTURE_SECRET = "tsubaki-fixture-secret-DO-NOT-LEAK-4242=="


def _valid_store_lines() -> list[str]:
    return [
        "# fixture store — tmp_path only, never a real secret",
        "FTMO_CTRADER_CLIENT_ID=fixture-client-id",
        f"FTMO_CTRADER_CLIENT_SECRET={FIXTURE_SECRET}",  # padded value survives
        "FTMO_CTRADER_ACCESS_TOKEN=fixture-access-token",
        "FTMO_CTRADER_REFRESH_TOKEN=fixture-refresh-token",
        "FTMO_CTRADER_ACCOUNT_ID=ACCT_SLOT_C",
    ]


def _write_store(path: Path, lines: list[str], mode: int = 0o600) -> Path:
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.chmod(path, mode)
    return path


@pytest.fixture
def ftmo_env_guard():
    """Snapshot + restore the FTMO_CTRADER_* env slice around each test
    (covers values the loader injects AND anything the test set itself)."""
    saved = {k: os.environ.get(k) for k in FTMO_STORE_KEYS}
    for k in FTMO_STORE_KEYS:
        os.environ.pop(k, None)
    yield
    for k, v in saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


class TestDefaultStorePath:
    def test_default_store_is_repo_data_dotfile(self):
        repo_root = Path(__file__).resolve().parents[1]
        assert DEFAULT_FTMO_STORE == repo_root / "data" / ".credentials.ftmo"


class TestFtmoStoreLoader:
    def test_round_trip_including_padded_value(self, tmp_path, ftmo_env_guard):
        store = _write_store(tmp_path / "store.ftmo", _valid_store_lines())
        loaded = load_ftmo_credentials(store)
        # split on FIRST '=' only — the base64-style padding survives intact
        assert os.environ["FTMO_CTRADER_CLIENT_SECRET"] == FIXTURE_SECRET
        assert os.environ["FTMO_CTRADER_ACCOUNT_ID"] == "ACCT_SLOT_C"
        assert os.environ["FTMO_CTRADER_CLIENT_ID"] == "fixture-client-id"
        assert os.environ["FTMO_CTRADER_ACCESS_TOKEN"] == "fixture-access-token"
        # return value carries key NAMES only — never values
        assert all(k.startswith("FTMO_CTRADER_") for k in loaded)
        assert FIXTURE_SECRET not in repr(loaded)

    def test_real_env_wins_over_store(self, tmp_path, ftmo_env_guard, monkeypatch):
        store = _write_store(tmp_path / "store.ftmo", _valid_store_lines())
        monkeypatch.setenv("FTMO_CTRADER_CLIENT_ID", "env-wins-value")
        loaded = load_ftmo_credentials(store)
        assert os.environ["FTMO_CTRADER_CLIENT_ID"] == "env-wins-value"
        assert "FTMO_CTRADER_CLIENT_ID" not in loaded  # not injected from store
        # store still feeds the keys the real env does not set
        assert os.environ["FTMO_CTRADER_CLIENT_SECRET"] == FIXTURE_SECRET

    def test_missing_store_names_path_and_hint(self, tmp_path, ftmo_env_guard):
        with pytest.raises(CredentialsNotAvailable) as ei:
            load_ftmo_credentials(tmp_path / "absent.ftmo")
        msg = str(ei.value)
        assert "absent.ftmo" in msg
        assert "--credentials-store" in msg

    def test_world_readable_store_refused_naming_mode(
        self, tmp_path, ftmo_env_guard
    ):
        store = _write_store(tmp_path / "store.ftmo", _valid_store_lines(), mode=0o644)
        with pytest.raises(CredentialsNotAvailable) as ei:
            load_ftmo_credentials(store)
        msg = str(ei.value)
        assert "0o644" in msg
        assert str(store) in msg
        assert FIXTURE_SECRET not in msg

    def test_missing_required_key_refused_naming_key(self, tmp_path, ftmo_env_guard):
        lines = [
            ln
            for ln in _valid_store_lines()
            if not ln.startswith("FTMO_CTRADER_ACCOUNT_ID=")
        ]
        store = _write_store(tmp_path / "store.ftmo", lines)
        with pytest.raises(CredentialsNotAvailable) as ei:
            load_ftmo_credentials(store)
        msg = str(ei.value)
        assert "FTMO_CTRADER_ACCOUNT_ID" in msg
        assert str(store) in msg
        assert FIXTURE_SECRET not in msg

    def test_duplicate_key_refused_naming_line(self, tmp_path, ftmo_env_guard):
        lines = _valid_store_lines() + ["FTMO_CTRADER_ACCOUNT_ID=ACCT_SLOT_C-dup"]
        store = _write_store(tmp_path / "store.ftmo", lines)
        dup_line_no = len(_valid_store_lines()) + 1
        with pytest.raises(CredentialsNotAvailable) as ei:
            load_ftmo_credentials(store)
        msg = str(ei.value)
        assert f"line {dup_line_no}" in msg
        assert "FTMO_CTRADER_ACCOUNT_ID" in msg
        # neither the fixture secret nor the duplicate VALUE may surface
        assert FIXTURE_SECRET not in msg
        assert "ACCT_SLOT_C-dup" not in msg

    def test_unknown_key_refused_naming_line(self, tmp_path, ftmo_env_guard):
        lines = _valid_store_lines() + ["NOT_FTMO_KEY=oops"]
        store = _write_store(tmp_path / "store.ftmo", lines)
        bad_line_no = len(_valid_store_lines()) + 1
        with pytest.raises(CredentialsNotAvailable) as ei:
            load_ftmo_credentials(store)
        msg = str(ei.value)
        assert f"line {bad_line_no}" in msg
        assert "unknown key" in msg
        assert "FTMO_CTRADER_" in msg  # known-key list still named
        # r1 L1: offending key text is never echoed — a fat-fingered secret
        # VALUE in key position must not surface in the refusal message
        assert "NOT_FTMO_KEY" not in msg
        assert "oops" not in msg
        assert FIXTURE_SECRET not in msg

    def test_secret_in_key_position_not_echoed(self, tmp_path, ftmo_env_guard):
        # r1 L1 hazard: a line whose KEY position carries a secret value —
        # the refusal names the line, never the offending text.
        lines = _valid_store_lines() + [f"{FIXTURE_SECRET}=not-a-key"]
        store = _write_store(tmp_path / "store.ftmo", lines)
        bad_line_no = len(_valid_store_lines()) + 1
        with pytest.raises(CredentialsNotAvailable) as ei:
            load_ftmo_credentials(store)
        msg = str(ei.value)
        assert f"line {bad_line_no}" in msg
        assert FIXTURE_SECRET not in msg

    def test_malformed_line_refused_naming_line(self, tmp_path, ftmo_env_guard):
        lines = _valid_store_lines() + ["no-equals-sign-here"]
        store = _write_store(tmp_path / "store.ftmo", lines)
        bad_line_no = len(_valid_store_lines()) + 1
        with pytest.raises(CredentialsNotAvailable) as ei:
            load_ftmo_credentials(store)
        assert f"line {bad_line_no}" in str(ei.value)


class TestRule1Gate:
    def test_held_session_refuses_naming_account_and_window(self, capsys, monkeypatch):
        monkeypatch.setattr(
            ftmo_mod, "_broker_status_probe", lambda: {"account_id": ACCT_SLOT_A}
        )
        with pytest.raises(SystemExit) as ei:
            _rule1_gate()
        assert ei.value.code == 2
        err = capsys.readouterr().err
        assert str(ACCT_SLOT_A) in err  # refusal echoes the probe id
        assert "RULE #1 REFUSAL" in err
        assert "supervised cutover window required" in err
        assert "docs/runbooks/ctrader-broker-runbook.md" in err

    def test_broker_unreachable_probe_none_proceeds(self, monkeypatch):
        # r1 fail-closed contract: the probe signals unreachability by
        # RETURNING None (mapping inside _broker_status_probe), never by
        # raising — a raising probe is now refusal, see the tests below.
        monkeypatch.setattr(ftmo_mod, "_broker_status_probe", lambda: None)
        assert _rule1_gate() is None  # window case — no exit

    def test_dual_account_payload_refuses_naming_all_held_accounts(
        self, capsys, monkeypatch
    ):
        """Card adeb77e3: the daemon may hold SEVERAL accounts — the gate
        names EVERY held id via accounts_held, still exit 2."""
        monkeypatch.setattr(
            ftmo_mod,
            "_broker_status_probe",
            lambda: {"account_id": ACCT_SLOT_A, "accounts_held": [ACCT_SLOT_A, ACCT_SLOT_C]},
        )
        with pytest.raises(SystemExit) as ei:
            _rule1_gate()
        assert ei.value.code == 2
        err = capsys.readouterr().err
        assert "RULE #1 REFUSAL" in err
        sorted_held = ",".join(
            str(x) for x in sorted([ACCT_SLOT_A, ACCT_SLOT_C])
        )
        assert f"accounts_held={sorted_held}" in err  # sorted numerically, BOTH named
        assert "supervised cutover window required" in err
        assert "docs/runbooks/ctrader-broker-runbook.md" in err

    def test_accounts_held_is_authoritative_when_present(
        self, capsys, monkeypatch
    ):
        """accounts_held (when present) is the naming source of truth — a
        payload whose legacy account_id names fewer accounts still refuses
        naming the FULL held set."""
        monkeypatch.setattr(
            ftmo_mod,
            "_broker_status_probe",
            lambda: {"account_id": ACCT_SLOT_A, "accounts_held": [ACCT_SLOT_C]},
        )
        with pytest.raises(SystemExit) as ei:
            _rule1_gate()
        assert ei.value.code == 2
        err = capsys.readouterr().err
        assert f"accounts_held={ACCT_SLOT_C}" in err
        # rin r1 L3 (was tautological `or True`): accounts_held is the SOLE
        # naming source — the payload's legacy account_id is NOT echoed.
        assert str(ACCT_SLOT_A) not in err

    def test_legacy_single_account_payload_still_refuses_unchanged(
        self, capsys, monkeypatch
    ):
        """Pre-adeb77e3 daemon payload (no accounts_held) → legacy naming
        path, unchanged behavior."""
        monkeypatch.setattr(
            ftmo_mod, "_broker_status_probe", lambda: {"account_id": ACCT_SLOT_A}
        )
        with pytest.raises(SystemExit) as ei:
            _rule1_gate()
        assert ei.value.code == 2
        err = capsys.readouterr().err
        assert f"status payload account_id={ACCT_SLOT_A}" in err
        assert "accounts_held" not in err

    def test_empty_accounts_held_falls_back_to_legacy_naming(
        self, capsys, monkeypatch
    ):
        monkeypatch.setattr(
            ftmo_mod,
            "_broker_status_probe",
            lambda: {"account_id": ACCT_SLOT_A, "accounts_held": []},
        )
        with pytest.raises(SystemExit) as ei:
            _rule1_gate()
        assert ei.value.code == 2
        err = capsys.readouterr().err
        assert f"status payload account_id={ACCT_SLOT_A}" in err

    def test_probe_protocol_error_raises_refuses_naming_class(
        self, capsys, monkeypatch
    ):
        from ctrader_broker.errors import BrokerProtocolError

        def raise_protocol_error():
            raise BrokerProtocolError("error envelope (fake)")

        monkeypatch.setattr(ftmo_mod, "_broker_status_probe", raise_protocol_error)
        with pytest.raises(SystemExit) as ei:
            _rule1_gate()
        assert ei.value.code == 2
        err = capsys.readouterr().err
        assert "RULE #1 REFUSAL" in err
        assert "BrokerProtocolError" in err

    def test_probe_generic_exception_refuses_fail_closed_not_proceed(
        self, capsys, monkeypatch
    ):
        def raise_weird():
            raise RuntimeError("unexpected probe fault (fake)")

        monkeypatch.setattr(ftmo_mod, "_broker_status_probe", raise_weird)
        with pytest.raises(SystemExit) as ei:
            _rule1_gate()
        assert ei.value.code == 2
        err = capsys.readouterr().err
        assert "RULE #1 REFUSAL" in err
        assert "RuntimeError" in err

    def test_dry_run_never_probes(self, tmp_path, monkeypatch):
        calls = {"probe": 0, "seams": 0}

        def _counting_probe():
            calls["probe"] += 1
            return {"account_id": ACCT_SLOT_A}  # would refuse if called

        def _counting_seams(feed_class=None):
            calls["seams"] += 1
            return feed_class

        monkeypatch.setattr(ftmo_mod, "_broker_status_probe", _counting_probe)
        monkeypatch.setattr(ftmo_mod, "validate_live_seams", _counting_seams)
        monkeypatch.setattr(ftmo_mod, "RESULTS_FILE", tmp_path / "results.json")
        result = asyncio.run(
            run_validation(
                pairs=["EURUSD"],
                conditions=["low_volatility"],
                orders_per_condition=4,
                spread_sampling_duration=1,
                dry_run=True,
            )
        )
        assert result.total_orders == 4
        assert calls["probe"] == 0  # dry-run bypasses the RULE #1 gate
        assert calls["seams"] == 0  # ...and the seam preflight


class TestLiveSeamPreflight:
    def test_stub_missing_both_seams_refuses_naming_them(self, capsys):
        class StubFeed:  # no get_last_price, no send_market_order
            pass

        with pytest.raises(SystemExit) as ei:
            validate_live_seams(StubFeed)
        assert ei.value.code == 2
        err = capsys.readouterr().err
        assert "get_last_price" in err
        assert "send_market_order" in err
        assert "C5-class order-transport work" in err

    def test_stub_with_seams_passes(self):
        class GoodFeed:
            def get_last_price(self, pair):  # noqa: ARG002 — stub seam
                return {"bid": 1.0, "ask": 1.0002}

            def send_market_order(self, pair, side, volume):  # noqa: ARG002
                return True

        assert validate_live_seams(GoodFeed) is GoodFeed

    def test_required_seam_names_match_contract(self):
        assert REQUIRED_FEED_SEAMS == ("get_last_price", "send_market_order")

    def test_committed_adapter_passes_preflight(self):
        """Card 0f35965c FLIP: the committed OpenApiSpotFeed now carries
        BOTH seams, so the preflight returns the real class instead of the
        card-25030c8e exit-2 refusal. That flip IS the cutover signal the
        original docstring called for; the refusal path itself stays
        covered by the stub tests above."""
        from adapters.ctrader.open_api_spot_feed import OpenApiSpotFeed

        assert validate_live_seams() is OpenApiSpotFeed


class TestSessionRiskAuthorityWiring:
    """Card 0f35965c — connect() wires a real ame_risk.RiskAuthority on the
    validation feed (consumer-side gate, CB2); execute_market_order passes
    LOTS to the send_market_order seam (the FX-units conversion is gone)."""

    def _bare_session(self):
        session = FTMOBrokerSession.__new__(FTMOBrokerSession)
        session.client_id = "cid"
        session.client_secret = "secret"
        session.access_token = "tok"
        session.refresh_token = "ref"
        session.account_id = ACCT_SLOT_C
        session._feed = None
        session.credentials_store = None
        return session

    def test_connect_wires_risk_authority_on_feed(self, monkeypatch):
        import adapters.ctrader.open_api_spot_feed as feed_mod
        from ame_risk import RiskAuthority

        wired: dict = {}

        class StubFeed:
            def __init__(self, **kw):  # noqa: ARG002 — kwargs echo
                wired["constructed"] = True

            # Card 88a18b2a FLIP: the stub previously mirrored the wrapper's
            # buggy assumption (async start) — the real OpenApiSpotFeed.start()
            # is SYNC (def -> bool). The stub now matches the real contract, so
            # a reintroduced `await self._feed.start()` fails this test with
            # TypeError 'bool' object can't be awaited.
            def start(self):
                return True

            def set_risk_authority(self, ra):
                wired["risk_authority"] = ra

        monkeypatch.setattr(feed_mod, "OpenApiSpotFeed", StubFeed)
        session = self._bare_session()
        asyncio.run(session.connect())
        assert wired.get("constructed") is True
        ra = wired.get("risk_authority")
        assert isinstance(ra, RiskAuthority)
        assert ra._risk_budget_pct == pytest.approx(0.02)
        assert ra._detail_provider is not None  # fail-loud contract satisfied


    def test_budget_mode_retires_trades_per_day_cap(self):
        """The wiring's risk_budget_pct (card 455dac59 retirement) keeps a
        100-order measurement run unrefused even with a full day of recorded
        trades; cap mode (no budget) refuses at MAX_TRADES_PER_DAY. This
        pins WHY connect() passes risk_budget_pct."""
        from ame_risk import GATE_TRADES_PER_DAY, MAX_TRADES_PER_DAY, RiskAuthority

        ra = RiskAuthority(
            initial_balance=100000.0,
            risk_budget_pct=0.02,
            open_positions_detail_provider=list,
        )
        for _ in range(MAX_TRADES_PER_DAY):
            ra.record_trade(strategy_id="ftmo-validation-seam")
        for i in range(100):
            decision = ra.check(
                strategy_id="ftmo-validation-seam", symbol="EURUSD", tf=1,
                risk_fraction=0.0,
            )
            assert decision.allowed, f"order {i + 1} refused: {decision.gate}"

        capped = RiskAuthority(initial_balance=100000.0)
        for _ in range(MAX_TRADES_PER_DAY):
            capped.record_trade(strategy_id="s")
        decision = capped.check(
            strategy_id="s", symbol="EURUSD", tf=1, risk_fraction=0.0
        )
        assert not decision.allowed
        assert decision.gate == GATE_TRADES_PER_DAY

    def test_execute_market_order_passes_lots_directly(self):
        session = FTMOBrokerSession.__new__(FTMOBrokerSession)
        seen: dict = {}

        class StubFeed:
            def get_last_price(self, pair):  # noqa: ARG002
                return {"bid": 1.10001, "ask": 1.10005, "timestamp": None}

            def send_market_order(self, pair, side, volume):
                seen.update(pair=pair, side=side, volume=volume)
                return True

        session._feed = StubFeed()
        record = asyncio.run(
            session.execute_market_order(
                pair="EURUSD", side="buy", volume_lots=0.01
            )
        )
        assert seen == {"pair": "EURUSD", "side": "buy", "volume": 0.01}
        assert record.status == "filled"
        assert record.volume_lots == 0.01
        assert record.fill_price == pytest.approx(1.10005)  # ask for a buy

    def test_execute_market_order_journals_reject(self):
        session = FTMOBrokerSession.__new__(FTMOBrokerSession)

        class StubFeed:
            def get_last_price(self, pair):  # noqa: ARG002
                return {"bid": 1.1, "ask": 1.1002, "timestamp": None}

            def send_market_order(self, pair, side, volume):  # noqa: ARG002
                return False

        session._feed = StubFeed()
        record = asyncio.run(
            session.execute_market_order(
                pair="EURUSD", side="sell", volume_lots=0.01
            )
        )
        assert record.status == "rejected"
        assert record.fill_price == 0.0

    def test_execute_market_order_without_price_refuses(self):
        session = FTMOBrokerSession.__new__(FTMOBrokerSession)

        class StubFeed:
            def get_last_price(self, pair):  # noqa: ARG002
                return None

            def send_market_order(self, pair, side, volume):  # noqa: ARG002
                raise AssertionError("must not be reached without a price")

        session._feed = StubFeed()
        with pytest.raises(ValueError, match="No spot price available"):
            asyncio.run(
                session.execute_market_order(
                    pair="EURUSD", side="buy", volume_lots=0.01
                )
            )


class TestSessionConnectSyncStartContract:
    """Card 88a18b2a regression — FTMOBrokerSession.connect() must call
    feed.start() SYNCHRONOUSLY. The live feed contract is `def start(...)
    -> bool` (open_api_spot_feed.py:548); the wrapper awaited that bool and
    every live validation run crashed with TypeError AFTER the auth verdict.
    These tests drive the real connect() path against mock feeds whose start()
    matches the REAL (sync) contract — an await-on-bool reintroduction fails
    them with TypeError 'bool' object can't be awaited, by construction.
    """

    def _bare_session(self):
        session = FTMOBrokerSession.__new__(FTMOBrokerSession)
        session.client_id = "cid"
        session.client_secret = "secret"
        session.access_token = "tok"
        session.refresh_token = "ref"
        session.account_id = ACCT_SLOT_C
        session._feed = None
        session.credentials_store = None
        return session

    def _patch_feed(self, monkeypatch, feed_cls):
        import adapters.ctrader.open_api_spot_feed as feed_mod

        monkeypatch.setattr(feed_mod, "OpenApiSpotFeed", feed_cls)

    def test_connect_completes_when_start_is_sync_bool_true(self, monkeypatch):
        """Mock feed with the REAL sync start() -> True: connect() completes,
        start() fired exactly once, and the returned bool never gets awaited.
        Any `await self._feed.start()` regression raises TypeError here."""
        from ame_risk import RiskAuthority

        calls: dict = {}

        class SyncStartFeed:
            def __init__(self, **kw):  # noqa: ARG002
                calls["constructed"] = True

            def start(self):  # sync — the real feed contract
                calls["start"] = calls.get("start", 0) + 1
                return True

            def set_risk_authority(self, ra):
                calls["risk_authority"] = ra

        self._patch_feed(monkeypatch, SyncStartFeed)
        session = self._bare_session()
        asyncio.run(session.connect())  # TypeError here == regression
        assert calls.get("constructed") is True
        assert calls.get("start") == 1  # exactly-once
        assert isinstance(calls.get("risk_authority"), RiskAuthority)
        assert session._feed is not None

    def test_sync_start_false_raises_connection_error(self, monkeypatch):
        """Sync start() -> False routes to ConnectionError — the bool return
        feeds the existing truthiness gate; it is consumed, never awaited."""

        class SyncStartFailFeed:
            def __init__(self, **kw):  # noqa: ARG002
                pass

            def start(self):
                return False

            def set_risk_authority(self, ra):  # noqa: ARG002 — unreachable here
                pass

        self._patch_feed(monkeypatch, SyncStartFailFeed)
        session = self._bare_session()
        with pytest.raises(ConnectionError, match="FTMO demo server"):
            asyncio.run(session.connect())


class TestConnectSubscribesPairs:
    """Card 5fb67498 regression — connect(pairs) must subscribe EVERY target
    symbol after start() and settle, so the feed's tick cache holds prices
    for every subscribed pair. The defect: connect() never subscribed, the
    cache stayed empty, sample_spread silently recorded ZERO samples, and
    execute_market_order raised 'No spot price available'. Drives the real
    connect() path against a mock feed whose tick cache fills ONLY on
    subscribe() (the real get_last_price contract: unsubscribed -> None) —
    no network, no broker dial, no daemon probe."""

    def _bare_session(self):
        session = FTMOBrokerSession.__new__(FTMOBrokerSession)
        session.client_id = "cid"
        session.client_secret = "secret"
        session.access_token = "tok"
        session.refresh_token = "ref"
        session.account_id = ACCT_SLOT_C
        session._feed = None
        session.credentials_store = None
        return session

    def _patch_feed(self, monkeypatch, feed_cls):
        import adapters.ctrader.open_api_spot_feed as feed_mod

        monkeypatch.setattr(feed_mod, "OpenApiSpotFeed", feed_cls)

    def test_connect_subscribes_every_pair_and_tick_cache_fills(
        self, monkeypatch
    ):
        import time as _time

        calls: dict = {"start": 0, "subscribed": []}
        ticks: dict = {}

        class TickCacheFeed:
            def __init__(self, **kw):  # noqa: ARG002 — kwargs echo
                pass

            def start(self):  # sync — the real feed contract (card 88a18b2a)
                calls["start"] += 1
                return True

            def subscribe(self, symbol_name):
                calls["subscribed"].append(symbol_name)
                ticks[symbol_name] = {
                    "bid": 1.10001,
                    "ask": 1.10005,
                    "timestamp": None,
                }
                return True

            def set_risk_authority(self, ra):  # noqa: ARG002
                pass

            def get_last_price(self, symbol_name):
                return ticks.get(symbol_name)  # None unless subscribed

        self._patch_feed(monkeypatch, TickCacheFeed)
        session = self._bare_session()
        pairs = ["EURUSD", "GBPUSD"]
        t0 = _time.monotonic()
        asyncio.run(session.connect(pairs=pairs))
        elapsed = _time.monotonic() - t0
        assert calls["start"] == 1  # start() exactly once, BEFORE subscribe
        assert calls["subscribed"] == pairs  # EVERY target pair subscribed
        for pair in pairs:
            spot = session._feed.get_last_price(pair)
            assert spot is not None, f"tick cache empty for {pair} after connect()"
            assert spot["bid"] > 0 and spot["ask"] > spot["bid"]
        assert elapsed >= 3.0  # the ~3s settle actually ran before return

    def test_connect_without_pairs_subscribes_nothing(self, monkeypatch):
        """pairs=None keeps the pre-card contract: no subscribe call, no
        3s settle — the no-quote callers (and the older wiring tests) stay
        fast and untouched."""

        class NoPairsFeed:
            def __init__(self, **kw):  # noqa: ARG002
                pass

            def start(self):
                return True

            def subscribe(self, symbol_name):  # noqa: ARG002
                raise AssertionError("subscribe must not fire without pairs")

            def set_risk_authority(self, ra):  # noqa: ARG002
                pass

        self._patch_feed(monkeypatch, NoPairsFeed)
        session = self._bare_session()
        asyncio.run(session.connect())
        assert session._feed is not None


class TestSampleSpreadFailLoud:
    """Card 5fb67498 — sample_spread must RAISE on zero samples. The old
    silent-empty return is what masked the missing subscription: a run
    with an empty tick cache produced a 'valid' result carrying zero
    spread data. A green suite that never exercises the zero-sample path
    would be worse than red."""

    def test_zero_samples_raises_never_silent_empty(self):
        session = FTMOBrokerSession.__new__(FTMOBrokerSession)

        class EmptyTickCacheFeed:
            def get_last_price(self, pair):  # noqa: ARG002 — cache empty
                return None

        session._feed = EmptyTickCacheFeed()
        with pytest.raises(RuntimeError, match="ZERO samples"):
            asyncio.run(
                session.sample_spread(pair="EURUSD", duration_seconds=1.0)
            )

    def test_nonzero_samples_still_returned(self):
        """Guard the fail-loud edge: a cache that DOES quote returns samples
        unchanged — the raise must never fire on a healthy window."""
        session = FTMOBrokerSession.__new__(FTMOBrokerSession)

        class QuotingFeed:
            def get_last_price(self, pair):  # noqa: ARG002
                return {"bid": 1.1, "ask": 1.1002, "timestamp": None}

        session._feed = QuotingFeed()
        samples = asyncio.run(
            session.sample_spread(pair="EURUSD", duration_seconds=1.0)
        )
        assert len(samples) >= 1
        assert samples[0].pair == "EURUSD"


class TestBrokerStatusProbeImportFallback:
    def test_probe_import_pattern_resolves_without_socket(self):
        """The dev-repo import pattern resolves under the pytest pythonpath
        (src/forex_bot on path -> ``ctrader_broker`` top-level; the test
        suite's established pattern). No socket is opened here — the probe
        itself stays monkeypatch-free but is never invoked against a live
        daemon from tests."""
        import ctrader_broker.client as _client_mod  # noqa: F401
        import ctrader_broker.errors as _errors_mod  # noqa: F401

        assert callable(ftmo_mod._broker_status_probe)
        assert hasattr(_client_mod, "BrokerClient")
        assert hasattr(_errors_mod, "BrokerUnavailableError")


class TestBrokerStatusProbeExceptionMapping:
    """r1 L3: direct unit tests of the probe's exception mapping — the
    exact surface M1 lives on. The REAL _broker_status_probe is exercised
    (not monkeypatched wholesale); only BrokerClient is stubbed so
    ``BrokerClient().status()`` raises the scenario exception."""

    @staticmethod
    def _stub_client(monkeypatch, exc):
        import ctrader_broker.client as client_mod

        class StubBrokerClient:
            def status(self):
                raise exc

        monkeypatch.setattr(client_mod, "BrokerClient", StubBrokerClient)

    def test_broker_unavailable_maps_to_none_and_gate_proceeds(
        self, capsys, monkeypatch
    ):
        from ctrader_broker.errors import BrokerUnavailableError

        self._stub_client(monkeypatch, BrokerUnavailableError("socket absent (fake)"))
        assert ftmo_mod._broker_status_probe() is None
        assert _rule1_gate() is None  # window case — no exit
        assert "RULE #1 REFUSAL" not in capsys.readouterr().err

    def test_oserror_maps_to_none_and_gate_proceeds(self, capsys, monkeypatch):
        self._stub_client(monkeypatch, OSError("connection refused (fake)"))
        assert ftmo_mod._broker_status_probe() is None
        assert _rule1_gate() is None  # window case — no exit
        assert "RULE #1 REFUSAL" not in capsys.readouterr().err

    def test_broker_protocol_error_maps_to_answered_and_gate_exits_2(
        self, capsys, monkeypatch
    ):
        from ctrader_broker.errors import BrokerProtocolError

        self._stub_client(monkeypatch, BrokerProtocolError("error envelope (fake)"))
        assert ftmo_mod._broker_status_probe() == {
            "probe": "answered-error",
            "error": "BrokerProtocolError",
        }
        with pytest.raises(SystemExit) as ei:
            _rule1_gate()
        assert ei.value.code == 2
        err = capsys.readouterr().err
        assert "RULE #1 REFUSAL" in err
        assert "BrokerProtocolError" in err  # exact answered-error class named

    def test_generic_exception_maps_to_answered_and_gate_exits_2(
        self, capsys, monkeypatch
    ):
        self._stub_client(monkeypatch, RuntimeError("daemon spoke garbage (fake)"))
        assert ftmo_mod._broker_status_probe() == {
            "probe": "answered-error",
            "error": "RuntimeError",
        }
        with pytest.raises(SystemExit) as ei:
            _rule1_gate()
        assert ei.value.code == 2
        err = capsys.readouterr().err
        assert "RULE #1 REFUSAL" in err
        assert "RuntimeError" in err  # exact answered-error class named


# ─── Card 25030c8e — committed staged configs (dir re-pointed to ACCT_SLOT_B,
# card 1d6cd25b: ACCT_SLOT_C = login, ctidTraderAccountId = ACCT_SLOT_B) ────
# C1 import pattern (mirrors tests/factory/test_research_account_ingest.py):
# importlib-load the report script; it self-inserts scripts/factory on
# sys.path and imports research_account_ingest by canonical name.
_REPO_ROOT = Path(__file__).resolve().parents[1]
_REPORT_SCRIPT = _REPO_ROOT / "scripts" / "factory" / "research_observation_report.py"
_report_spec = importlib.util.spec_from_file_location(
    "research_observation_report_card25030c8e", _REPORT_SCRIPT
)
research_report = importlib.util.module_from_spec(_report_spec)
_report_spec.loader.exec_module(research_report)
research_ingest = sys.modules["research_account_ingest"]

STAGED_DIR = _REPO_ROOT / "config" / "engines" / "slot-b" / "staged"  # card b3a20b79: dir aliased to slot name
BARS_STAGED = STAGED_DIR / "research-bars-staged.yaml"
FILLS_STAGED = STAGED_DIR / "research-fills-staged.yaml"
ACCOUNT_ACCT_SLOT_B = "ACCT_SLOT_B"


# Card 1d6cd25b re-point: dir renamed ACCT_SLOT_C -> ACCT_SLOT_B (login ->
# ctidTraderAccountId); fixtures elsewhere in this file that cite ACCT_SLOT_C
# are self-contained synthetic store/status values and stay as written.
class TestStagedAccountACCT_SLOT_B:
    def test_staged_docs_match_c1_schemas_and_endpoint(self):
        bars = research_ingest.load_staged_bars(BARS_STAGED)
        fills = research_ingest.load_staged_fills(FILLS_STAGED)
        assert bars["schema"] == research_ingest.BARS_SCHEMA == "research_bars_staged_v1"
        assert (
            fills["schema"] == research_ingest.FILLS_SCHEMA == "research_fills_staged_v1"
        )
        assert bars["endpoint"] == "staged://ftmo-validation-ACCT_SLOT_B"
        assert fills["endpoint"] == "staged://ftmo-validation-ACCT_SLOT_B"
        # EMPTY rows = honest fresh-account state (C1 loaders accept zero rows)
        assert bars["bars"] == []
        assert fills["fills"] == []
        # mock-only guard: staged configs never carry a connection host
        assert "host" not in bars
        assert "host" not in fills

    def _ingest_to(self, db_path: Path) -> int:
        return research_ingest.main(
            [
                "--account-id",
                ACCOUNT_ACCT_SLOT_B,
                "--store",
                str(db_path),
                "--bars",
                str(BARS_STAGED),
                "--fills",
                str(FILLS_STAGED),
            ]
        )

    def test_zero_row_ingest_into_tmp_store(self, tmp_path):
        db = tmp_path / "ftmo-ACCT_SLOT_B.duckdb"
        assert self._ingest_to(db) == 0
        stats = research_ingest.ResearchAccountStore(db).stats()
        assert stats["bars_total"] == 0
        assert stats["fills_total"] == 0

    def test_observation_report_zero_state_exit0(self, tmp_path, capsys):
        db = tmp_path / "ftmo-ACCT_SLOT_B.duckdb"
        assert self._ingest_to(db) == 0
        rc = research_report.main(["--store", str(db)])
        assert rc == 0
        out = capsys.readouterr().out
        assert "zero-state" in out.lower()
        doc = research_report.build_report(db)
        assert doc["zero_state"] is True
        assert doc["bars_total"] == 0
        assert doc["fills_total"] == 0
        assert doc["strategies"] == []
