"""Unit tests for the hourly stale-order check (card a41fe19f, child 2/3).

Fakes only — never touches a broker, an account, a network, or the live
engine. Coverage map:
- AC1: one test per table row (12 rows), in dry AND enforce mode.
- AC2: fresh order left alone; flag off → no thread, no read, no row.
- AC3: every decision leaves one journal line and one jsonl row; the
  emission ledger is never written.
- AC4: forming bar never read (decoy); unregistered family keeps;
  missing bars keep; raising evaluate keeps with check_error.
- Named danger: per family, minimum-1 bars → bars_unavailable (evaluate
  not trusted, no cancel); minimum bars → a real evaluation.
- Rule 31 boundaries: 3599/3600/86400/86401 s; min-1/min bars; missing
  registry file; truncated last line; empty client_order_id; unknown
  strategy_id; family sentinel "unknown"; pass before any bars exist.
- Cancel outcomes in enforce: True / False / raise; only cancel_order
  is ever called on the feed (recording fake), in both modes.
"""

from __future__ import annotations

import json
import logging
import threading
import time
import types
from datetime import datetime, timedelta, timezone

import pytest

from forex_bot.adapters.ctrader import stale_order_check as soc
from forex_bot.adapters.ctrader.stale_orders import REGISTRY_FILENAME

NOW = datetime(2026, 12, 15, 12, 0, 0, tzinfo=timezone.utc)
LABEL = "cand-1 [demo-roster]"


# ── fakes ───────────────────────────────────────────────────────────────


class _Bar:
    """Bar stand-in (duck-typed): avoids importing the backtest package."""

    def __init__(self, close, minutes_ago=1):
        self.time = NOW - timedelta(minutes=minutes_ago)
        self.open = close
        self.high = close + 1
        self.low = close - 1
        self.close = close
        self.volume = 1.0


def _bar(close, minutes_ago=1):
    return _Bar(close, minutes_ago)


class _Sig:
    """Minimal signal stand-in (direction is what the check compares)."""

    def __init__(self, direction):
        self.direction = direction


class _Strategy:
    """Fake roster strategy: fake attrs + canned evaluate outcome."""

    def __init__(self, name=LABEL, symbols=("USDJPY",), outcome=None, attrs=None, record_calls=False):
        self.name = name
        self.symbols = list(symbols)
        self.outcome = outcome  # None (evaluate not implemented) | _Sig | "raise" | callable
        self.attrs = attrs or {}
        for k, v in self.attrs.items():
            setattr(self, k, v)
        self.calls = []
        self.record_calls = record_calls

    def evaluate(self, state):
        self.calls.append(list(state.bars))
        if self.record_calls:
            return None
        if isinstance(self.outcome, Exception):
            raise self.outcome
        if callable(self.outcome) and not isinstance(self.outcome, _Sig):
            return self.outcome(state)
        return self.outcome


class _RecordingFeed:
    """Records EVERY attribute access; only cancel_order may appear."""

    def __init__(self, cancel_result=True, cancel_raises=False):
        object.__setattr__(self, "_accessed", [])
        object.__setattr__(self, "_cancel_calls", [])
        object.__setattr__(self, "_cancel_result", cancel_result)
        object.__setattr__(self, "_cancel_raises", cancel_raises)

    def __getattribute__(self, name):
        if not name.startswith("_"):
            object.__getattribute__(self, "_accessed").append(name)
        return object.__getattribute__(self, name)

    def cancel_order(self, order_id, **kwargs):
        self._cancel_calls.append(order_id)
        if self._cancel_raises:
            raise RuntimeError("boom")
        return self._cancel_result


class _Engine:
    """Fake engine carrying exactly what the check touches."""

    def __init__(self, tmp_path, strategies=(), families=None, bars=None, mode="dry",
                 current_bar=None, feed=None):
        self._config = types.SimpleNamespace(
            stale_order_check_enabled=True,
            stale_order_check_mode=mode,
            bar_period_minutes=5,
            ladder_state_path=str(tmp_path / "state" / "ladder.json"),
        )
        self._strategies = list(strategies)
        self._strategy_families = dict(families or {})
        self._bars = dict(bars or {})
        # Rework F2: the fakes carry the same lock + generation contract
        # the real engine exposes to signal_check.
        self._lock = threading.RLock()
        self._bar_cache_generation = 0
        self._current_bar = dict(current_bar or {})
        self._market_feed = feed if feed is not None else _RecordingFeed()


def _record(**over):
    rec = {
        "type": "open",
        "registry_key": "key-1",
        "client_order_id": "oid-1",
        "account_id": "1111111",
        "symbol": "USDJPY",
        "timeframe": "M5",
        "direction": "long",
        "strategy_id": LABEL,
        "strategy_family": "unknown",
        "entry_level": 150.0,
        "placed_at": (NOW - timedelta(hours=2)).isoformat(),
        "broker_created_at": None,
        "signal_time": (NOW - timedelta(hours=2, minutes=5)).isoformat(),
    }
    rec.update(over)
    return rec


def _write_registry(tmp_path, records, truncate_last=False):
    d = tmp_path / "state"
    d.mkdir(parents=True, exist_ok=True)
    path = d / REGISTRY_FILENAME
    lines = [json.dumps(r) for r in records]
    if truncate_last:
        lines.append('{"type": "open", "registry_key": "trunc')
    path.write_text("\n".join(lines) + "\n")
    return path


def _run_pass(engine, tmp_path, records, truncate_last=False, now=NOW):
    checks = tmp_path / "state" / soc.CHECKS_FILENAME
    if checks.exists():
        checks.unlink()
    _write_registry(tmp_path, records, truncate_last=truncate_last)
    handled = soc.run_stale_order_pass(engine, now=NOW)
    rows = []
    if checks.exists():
        rows = [json.loads(line) for line in checks.read_text().splitlines() if line.strip()]
    return handled, rows


def _mk_engine(tmp_path, mode="dry", **kw):
    strat = _Strategy(attrs={"breakout_lookback": 8, "adx_period": 14})
    kw.setdefault("strategies", (strat,))
    kw.setdefault("families", {LABEL: "killzone_adx_grid_v5"})
    return _Engine(tmp_path, mode=mode, **kw)


@pytest.fixture()
def caplog_info(caplog):
    caplog.set_level(logging.INFO, logger="ayumi.forward_test")
    return caplog


# ── AC1: one test per table row, dry AND enforce ────────────────────────


def test_row1_age_unknown(tmp_path, caplog_info):
    for mode in ("dry", "enforce"):
        eng = _mk_engine(tmp_path, mode=mode)
        rec = _record(placed_at="not-a-timestamp")
        _, rows = _run_pass(eng, tmp_path, [rec], now=NOW)
        assert len(rows) == 1 and rows[0]["decision"] == "keep" and rows[0]["reason"] == "age_unknown"
        assert rows[0]["mode"] == mode and rows[0]["cancel_sent"] is None


def test_row2_under_1h(tmp_path):
    for mode in ("dry", "enforce"):
        eng = _mk_engine(tmp_path, mode=mode)
        rec = _record(placed_at=(NOW - timedelta(seconds=3599)).isoformat())
        _, rows = _run_pass(eng, tmp_path, [rec], now=NOW)
        assert rows[0]["decision"] == "keep" and rows[0]["reason"] == "under_1h"


def test_row3_no_broker_id(tmp_path):
    for mode in ("dry", "enforce"):
        eng = _mk_engine(tmp_path, mode=mode)
        rec = _record(client_order_id="", placed_at=(NOW - timedelta(hours=30)).isoformat())
        _, rows = _run_pass(eng, tmp_path, [rec], now=NOW)
        assert rows[0]["decision"] == "keep" and rows[0]["reason"] == "no_broker_id"


def test_row4_over_24h(tmp_path):
    for mode, sent in (("dry", None), ("enforce", True)):
        feed = _RecordingFeed(cancel_result=True)
        eng = _mk_engine(tmp_path, mode=mode, feed=feed)
        rec = _record(placed_at=(NOW - timedelta(hours=25)).isoformat())
        _, rows = _run_pass(eng, tmp_path, [rec], now=NOW)
        assert rows[0]["decision"] == "cancel" and rows[0]["reason"] == "over_24h"
        assert rows[0]["cancel_sent"] is sent
        assert len(feed._cancel_calls) == (1 if mode == "enforce" else 0)


def test_row5_over_24h_unregistered():
    # record absent is unreachable through the registry pass; pure level
    facts = {"placed_at": (NOW - timedelta(hours=25)).isoformat()}
    assert soc.decide_stale_order(NOW, facts, None) == ("cancel", "over_24h_unregistered")


def test_row6_unregistered():
    facts = {"placed_at": (NOW - timedelta(hours=2)).isoformat()}
    assert soc.decide_stale_order(NOW, facts, None) == ("keep", "unregistered")


def test_row7_strategy_unsupported(tmp_path):
    for mode in ("dry", "enforce"):
        # unknown label AND known label with sentinel family both keep
        eng = _mk_engine(tmp_path, mode=mode)
        rec = _record(strategy_id="ghost [demo-roster]")
        _, rows = _run_pass(eng, tmp_path, [rec], now=NOW)
        assert rows[0]["reason"] == "strategy_unsupported"
        eng2 = _mk_engine(tmp_path, mode=mode, families={LABEL: "unknown"})
        _, rows2 = _run_pass(eng2, tmp_path, [_record(registry_key="k2")], now=NOW)
        assert rows2[0]["reason"] == "strategy_unsupported"


def test_row8_bars_unavailable(tmp_path):
    for mode in ("dry", "enforce"):
        eng = _mk_engine(tmp_path, mode=mode, bars={})  # no bars at all
        _, rows = _run_pass(eng, tmp_path, [_record()], now=NOW)
        assert rows[0]["decision"] == "keep" and rows[0]["reason"] == "bars_unavailable"


def test_row9_check_error(tmp_path):
    for mode in ("dry", "enforce"):
        strat = _Strategy(attrs={"breakout_lookback": 8, "adx_period": 14},
                          outcome=RuntimeError("kaboom"))
        eng = _mk_engine(tmp_path, mode=mode)
        eng._strategies = [strat]
        eng._bars = {"USDJPY:5": [_bar(150.0, i + 1) for i in range(40)]}
        _, rows = _run_pass(eng, tmp_path, [_record()], now=NOW)
        assert rows[0]["decision"] == "keep" and rows[0]["reason"] == "check_error"
        assert "kaboom" in rows[0]["error"]


def test_row10_signal_valid(tmp_path):
    for mode in ("dry", "enforce"):
        strat = _Strategy(attrs={"breakout_lookback": 8, "adx_period": 14}, outcome=_Sig("long"))
        eng = _mk_engine(tmp_path, mode=mode)
        eng._strategies = [strat]
        eng._bars = {"USDJPY:5": [_bar(150.0, i) for i in range(1, 41)]}
        _, rows = _run_pass(eng, tmp_path, [_record()], now=NOW)
        assert rows[0]["decision"] == "keep" and rows[0]["reason"] == "signal_valid"


def test_row11_signal_invalid(tmp_path):
    for mode in ("dry", "enforce"):
        feed = _RecordingFeed(cancel_result=True)
        strat = _Strategy(attrs={"breakout_lookback": 8, "adx_period": 14}, outcome=_Sig("short"))
        eng = _mk_engine(tmp_path, mode=mode, feed=feed)
        eng._strategies = [strat]
        eng._bars = {"USDJPY:5": [_bar(150.0, i) for i in range(1, 41)]}
        _, rows = _run_pass(eng, tmp_path, [_record()], now=NOW)
        assert rows[0]["reason"] == "signal_invalid"
        assert rows[0]["decision"] == "cancel"
        assert len(feed._cancel_calls) == (1 if mode == "enforce" else 0)
        if mode == "enforce":
            assert rows[0]["cancel_sent"] is True


def test_row12_cancel_unconfirmed(tmp_path):
    # False return and raising call both leave the order alone.
    for cancel_raises in (False, True):
        feed = _RecordingFeed(cancel_result=False, cancel_raises=cancel_raises)
        eng = _mk_engine(tmp_path, mode="enforce", feed=feed)
        rec = _record(placed_at=(NOW - timedelta(hours=25)).isoformat())
        _, rows = _run_pass(eng, tmp_path, [rec], now=NOW)
        assert rows[0]["decision"] == "leave" and rows[0]["reason"] == "cancel_unconfirmed"
        assert rows[0]["cancel_sent"] is False


# ── AC2: fresh order + flag off ─────────────────────────────────────────


def test_fresh_order_left_alone(tmp_path):
    for mode in ("dry", "enforce"):
        feed = _RecordingFeed()
        eng = _mk_engine(tmp_path, mode=mode, feed=feed)
        rec = _record(placed_at=(NOW - timedelta(minutes=10)).isoformat())
        _, rows = _run_pass(eng, tmp_path, [rec], now=NOW)
        assert rows[0]["reason"] == "under_1h"
        assert feed._cancel_calls == []


class _ThreadRecorder:
    instances: list = []

    def __init__(self, target=None, name=None, daemon=None, **kw):
        self.target = target
        self.name = name
        self.daemon = daemon
        self.started = False
        type(self).instances.append(self)

    def start(self):
        self.started = True


def test_flag_off_starts_no_thread(tmp_path, monkeypatch):
    import importlib

    fte = importlib.import_module("forex_bot.adapters.ctrader.forward_test_engine")
    eng = fte.ForwardTestEngine.__new__(fte.ForwardTestEngine)
    eng._config = types.SimpleNamespace(stale_order_check_enabled=False, stale_order_check_mode="dry")
    eng._stop_stale_order_check = threading.Event()
    eng._stale_order_check_thread = None
    monkeypatch.setattr(fte.threading, "Thread", _ThreadRecorder)
    _ThreadRecorder.instances = []
    eng._maybe_start_stale_order_check()
    assert _ThreadRecorder.instances == []
    assert eng._stale_order_check_thread is None


def test_flag_on_starts_daemon_thread(tmp_path, monkeypatch):
    import importlib

    fte = importlib.import_module("forex_bot.adapters.ctrader.forward_test_engine")
    eng = fte.ForwardTestEngine.__new__(fte.ForwardTestEngine)
    eng._config = types.SimpleNamespace(stale_order_check_enabled=True, stale_order_check_mode="enforce")
    eng._stop_stale_order_check = threading.Event()
    eng._stale_order_check_thread = None
    monkeypatch.setattr(fte.threading, "Thread", _ThreadRecorder)
    _ThreadRecorder.instances = []
    eng._maybe_start_stale_order_check()
    assert len(_ThreadRecorder.instances) == 1
    th = _ThreadRecorder.instances[0]
    assert th.started and th.daemon and th.name == "forward-test-stale-order-check"
    assert th.target == eng._stale_order_check_loop
    # stop sets the event and joins
    joined = []

    class _FakeThread:
        def join(self, timeout=None):
            joined.append(timeout)

    eng._stale_order_check_thread = _FakeThread()
    eng._stop_stale_order_check_thread()
    assert eng._stop_stale_order_check.is_set() and joined == [10.0]
    assert eng._stale_order_check_thread is None


def test_loop_waits_to_whole_hour_and_set_event_skips_pass(monkeypatch):
    import importlib

    fte = importlib.import_module("forex_bot.adapters.ctrader.forward_test_engine")

    assert fte.ForwardTestEngine._seconds_to_next_hour(datetime(2026, 12, 15, 12, 0, 0)) == 3600
    assert fte.ForwardTestEngine._seconds_to_next_hour(datetime(2026, 12, 15, 12, 59, 59, 500000)) == 0.5

    eng = fte.ForwardTestEngine.__new__(fte.ForwardTestEngine)
    eng._stop_stale_order_check = threading.Event()
    eng._stop_stale_order_check.set()  # already stopped: loop must exit before any pass
    calls = []
    monkeypatch.setattr(soc, "run_stale_order_pass", lambda e, **kw: calls.append(1))
    eng._stale_order_check_loop()
    assert calls == []


def test_failing_pass_is_contained(monkeypatch):
    """G6: an exception inside a pass is one warning line, never an
    escape into the engine's loop."""
    import importlib

    fte = importlib.import_module("forex_bot.adapters.ctrader.forward_test_engine")
    eng = fte.ForwardTestEngine.__new__(fte.ForwardTestEngine)
    eng._stop_stale_order_check = threading.Event()
    calls = {"n": 0}

    def fake_pass(e, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("pass exploded")
        eng._stop_stale_order_check.set()  # end the loop after the retry
        return 0

    monkeypatch.setattr(soc, "run_stale_order_pass", fake_pass)
    monkeypatch.setattr(
        type(eng), "_seconds_to_next_hour", staticmethod(lambda now=None: 0.01)
    )
    eng._stale_order_check_loop()  # must not raise
    assert calls["n"] == 2


# ── AC3: journal line + jsonl row; ledger untouched ─────────────────────


def test_journal_line_and_row_and_no_ledger(tmp_path, caplog_info):
    eng = _mk_engine(tmp_path, mode="dry")
    rec = _record()
    _, rows = _run_pass(eng, tmp_path, [rec], now=NOW)
    assert len(rows) == 1
    row = rows[0]
    for field in ("ts", "registry_key", "client_order_id", "account_id", "symbol",
                  "timeframe", "direction", "strategy_id", "age_seconds",
                  "decision", "reason", "mode", "cancel_sent"):
        assert field in row
    assert row["age_seconds"] == 7200
    journal = [r for r in caplog_info.records if "stale-order check" in r.getMessage()]
    assert len(journal) == 1
    assert "strategy_unsupported" in journal[0].getMessage() or "strategy=" in journal[0].getMessage()
    files = {p.name for p in (tmp_path / "state").iterdir()}
    assert files == {REGISTRY_FILENAME, soc.CHECKS_FILENAME}  # no emission ledger row/file


# ── AC4: forming bar decoy, keeps ───────────────────────────────────────


def test_forming_bar_never_read(tmp_path):
    seen_last_closes = []
    strat = _Strategy(attrs={"breakout_lookback": 8, "adx_period": 14}, record_calls=True)

    def spy(state):
        seen_last_closes.append(state.bars[-1].close)
        return None

    strat.evaluate = spy
    eng = _mk_engine(tmp_path, mode="dry")
    eng._strategies = [strat]
    eng._bars = {"USDJPY:5": [_bar(150.0, i + 1) for i in range(40)]}
    eng._current_bar = {"USDJPY:5": _bar(999.0)}  # decoy forming bar
    _, rows = _run_pass(eng, tmp_path, [_record()], now=NOW)
    assert rows[0]["reason"] == "signal_invalid"
    assert all(c != 999.0 for c in seen_last_closes)


def test_pass_before_any_bars_exist(tmp_path):
    eng = _mk_engine(tmp_path, mode="enforce")
    eng._bars = {}  # self._bars empty at cold start
    rec = _record()
    _, rows = _run_pass(eng, tmp_path, [rec], now=NOW)
    assert rows[0]["reason"] == "bars_unavailable"


# ── Named danger: per-family minimums from REAL strategy guards ─────────


def _family_fixtures(tmp_path, family, attrs, symbol, tf, min_bars):
    real = _real_strategy(family, symbol, attrs)
    full = dict(attrs)
    full.setdefault("breakout_lookback", 8)
    full.setdefault("adx_period", 14)
    full.setdefault("rsi_period", 14)
    wrapper = _Strategy(name=LABEL, symbols=(symbol,), outcome=None, attrs=full)

    def _eval(state):
        wrapper.calls.append(list(state.bars))
        return real.evaluate(state)

    wrapper.evaluate = _eval  # the REAL guard + evaluation
    eng = _Engine(tmp_path, strategies=(wrapper,), families={LABEL: family}, mode="dry")
    return eng, wrapper, min_bars


def _imp(path):
    import importlib

    return importlib.import_module(path)


def _real_strategy(family, symbol, attrs):
    v2 = _imp("forex_bot.factory.templates.strategies_v2")
    V2Config = v2.V2Config

    if family == "killzone_adx_grid_v5":
        mod = _imp("forex_bot.factory.templates.strategies_confluence")
        return mod.KillzoneAdxConfluenceStrategy(V2Config(symbol=symbol), **attrs)
    if family == "donchian_rsi_grid_v5":
        mod = _imp("forex_bot.factory.templates.strategies_confluence")
        return mod.DonchianRsiRegimeStrategy(V2Config(symbol=symbol), **attrs)
    mod = _imp("forex_bot.factory.templates.strategies_htf")
    return mod.DonchianRsiHtfAlignedStrategy(V2Config(symbol=symbol), **attrs)


@pytest.mark.parametrize(
    "family,attrs,symbol,tf,min_bars",
    [
        ("killzone_adx_grid_v5", {"adx_threshold": 22.0}, "USDJPY", "M5", 32),
        ("donchian_rsi_grid_v5", {"donchian_period": 24}, "EURUSD", "M5", 41),
        ("donchian_rsi_htf_grid_v7", {"donchian_period": 26, "htf_ema_period": 80}, "XAUUSD", "M15", 328),
    ],
)
def test_named_danger_minimum_minus_one_keeps(tmp_path, family, attrs, symbol, tf, min_bars):
    eng, wrapper, _ = _family_fixtures(tmp_path, family, attrs, symbol, tf, min_bars)
    eng._bars = {f"{symbol}:5" if tf == "M5" else f"{symbol}:15": [_bar(1.0, i + 1) for i in range(min_bars - 1)]}
    rec = _record(symbol=symbol, timeframe=tf)
    _, rows = _run_pass(eng, tmp_path, [rec], now=NOW)
    assert rows[0]["reason"] == "bars_unavailable"
    assert rows[0]["decision"] == "keep"
    assert wrapper.calls == []  # the short-bars None is never trusted


@pytest.mark.parametrize(
    "family,attrs,symbol,tf,min_bars",
    [
        ("killzone_adx_grid_v5", {"adx_threshold": 22.0}, "USDJPY", "M5", 32),
        ("donchian_rsi_grid_v5", {"donchian_period": 24}, "EURUSD", "M5", 41),
        ("donchian_rsi_htf_grid_v7", {"donchian_period": 26, "htf_ema_period": 80}, "XAUUSD", "M15", 328),
    ],
)
def test_named_danger_minimum_is_a_real_evaluation(tmp_path, family, attrs, symbol, tf, min_bars):
    eng, wrapper, _ = _family_fixtures(tmp_path, family, attrs, symbol, tf, min_bars)
    eng._bars = {f"{symbol}:5" if tf == "M5" else f"{symbol}:15": [_bar(1.0, i + 1) for i in range(min_bars)]}
    rec = _record(symbol=symbol, timeframe=tf)
    _, rows = _run_pass(eng, tmp_path, [rec], now=NOW)
    assert len(wrapper.calls) == 1  # evaluate ran at exactly the minimum
    assert rows[0]["reason"] in ("signal_invalid", "signal_valid", "check_error")


def test_minimum_values_derived_from_params():
    conf = _imp("forex_bot.factory.templates.strategies_confluence")
    KillzoneAdxConfluenceStrategy = conf.KillzoneAdxConfluenceStrategy
    DonchianRsiRegimeStrategy = conf.DonchianRsiRegimeStrategy
    DonchianRsiHtfAlignedStrategy = _imp(
        "forex_bot.factory.templates.strategies_htf"
    ).DonchianRsiHtfAlignedStrategy
    V2Config = _imp("forex_bot.factory.templates.strategies_v2").V2Config

    kz = KillzoneAdxConfluenceStrategy(V2Config(symbol="USDJPY"), adx_threshold=22.0)
    dc = DonchianRsiRegimeStrategy(V2Config(symbol="EURUSD"), donchian_period=24)
    htf = DonchianRsiHtfAlignedStrategy(
        V2Config(symbol="XAUUSD"), donchian_period=26, htf_ema_period=80
    )
    assert soc.family_minimum("killzone_adx_grid_v5", kz, 5) == 32
    assert soc.family_minimum("donchian_rsi_grid_v5", dc, 5) == 41
    assert soc.family_minimum("donchian_rsi_htf_grid_v7", htf, 15) == 328
    assert soc.family_minimum("unknown_family", kz, 5) is None


# ── Positive / negative signal per family ───────────────────────────────


@pytest.mark.parametrize(
    "family,attrs,symbol,tf,dirn,expect",
    [
        (
            "killzone_adx_grid_v5", {"breakout_lookback": 8, "adx_period": 14},
            "USDJPY", "M5", "long", "signal_valid",
        ),
        (
            "killzone_adx_grid_v5", {"breakout_lookback": 8, "adx_period": 14},
            "USDJPY", "M5", "short", "signal_invalid",
        ),
        (
            "donchian_rsi_grid_v5", {"donchian_period": 24, "rsi_period": 14},
            "EURUSD", "M5", "long", "signal_valid",
        ),
        (
            "donchian_rsi_grid_v5", {"donchian_period": 24, "rsi_period": 14},
            "EURUSD", "M5", "short", "signal_invalid",
        ),
        (
            "donchian_rsi_htf_grid_v7",
            {"donchian_period": 26, "rsi_period": 14, "htf_ema_period": 80},
            "XAUUSD", "M15", "long", "signal_valid",
        ),
        (
            "donchian_rsi_htf_grid_v7",
            {"donchian_period": 26, "rsi_period": 14, "htf_ema_period": 80},
            "XAUUSD", "M15", "short", "signal_invalid",
        ),
    ],
)
def test_signal_positive_negative_per_family(tmp_path, family, attrs, symbol, tf, dirn, expect):
    strat = _Strategy(attrs=attrs, outcome=_Sig(dirn), symbols=(symbol,))
    eng = _Engine(tmp_path, strategies=(strat,), families={LABEL: family}, mode="dry")
    minutes = int(tf[1:])
    eng._bars = {f"{symbol}:{minutes}": [_bar(1.0, i + 1) for i in range(400)]}
    rec = _record(symbol=symbol, timeframe=tf, direction="long")
    _, rows = _run_pass(eng, tmp_path, [rec], now=NOW)
    assert rows[0]["reason"] == expect


def test_none_at_full_bars_is_signal_invalid(tmp_path):
    strat = _Strategy(attrs={"breakout_lookback": 8, "adx_period": 14}, outcome=None)
    eng = _mk_engine(tmp_path, mode="dry")
    eng._strategies = [strat]
    eng._bars = {"USDJPY:5": [_bar(150.0, i + 1) for i in range(40)]}
    _, rows = _run_pass(eng, tmp_path, [_record()], now=NOW)
    assert rows[0]["reason"] == "signal_invalid"


# ── Rule 31 boundaries ──────────────────────────────────────────────────


def test_age_boundaries():
    def decide(seconds, record=None):
        facts = {"placed_at": (NOW - timedelta(seconds=seconds)).isoformat()}
        return soc.decide_stale_order(NOW, facts, record)

    assert decide(3599, _record())[1] == "under_1h"
    assert decide(3600, _record())[1] != "under_1h"  # 3600 s is IN the 1-24h rows
    assert decide(3600, None) == ("keep", "unregistered")
    assert decide(86400, _record())[1] != "over_24h"  # 86400 s inclusive: signal-check row
    assert decide(86400, None) == ("keep", "unregistered")
    assert decide(86401, _record()) == ("cancel", "over_24h")
    assert decide(86401, None) == ("cancel", "over_24h_unregistered")


def test_missing_registry_file_is_silent_nothing(tmp_path):
    eng = _mk_engine(tmp_path, mode="enforce")
    handled, rows = _run_pass(eng, tmp_path, [])  # no records written
    assert handled == 0 and rows == []
    assert not (tmp_path / "state" / soc.CHECKS_FILENAME).exists()


def test_truncated_last_line_skipped(tmp_path):
    eng = _mk_engine(tmp_path, mode="dry")
    _, rows = _run_pass(eng, tmp_path, [_record()], truncate_last=True, now=NOW)
    assert len(rows) == 1 and rows[0]["registry_key"] == "key-1"


def test_one_open_one_closed_record_yields_one_decision(tmp_path):
    eng = _mk_engine(tmp_path, mode="dry")
    closed = {"type": "close", "registry_key": "key-1", "client_order_id": "oid-1",
              "reason": "filled", "closed_at": NOW.isoformat()}
    rec2 = _record(registry_key="key-2", client_order_id="oid-2")
    _, rows = _run_pass(eng, tmp_path, [_record(), closed, rec2], now=NOW)
    assert len(rows) == 1 and rows[0]["registry_key"] == "key-2"


# ── Cancel outcomes + only cancel_order ─────────────────────────────────


def test_cancel_true_records_one_call(tmp_path):
    feed = _RecordingFeed(cancel_result=True)
    eng = _mk_engine(tmp_path, mode="enforce", feed=feed)
    rec = _record(placed_at=(NOW - timedelta(hours=30)).isoformat())
    _, rows = _run_pass(eng, tmp_path, [rec], now=NOW)
    assert rows[0]["cancel_sent"] is True and rows[0]["decision"] == "cancel"
    assert feed._cancel_calls == ["oid-1"]


def test_cancel_false_no_further_calls(tmp_path):
    feed = _RecordingFeed(cancel_result=False)
    eng = _mk_engine(tmp_path, mode="enforce", feed=feed)
    rec = _record(placed_at=(NOW - timedelta(hours=30)).isoformat())
    _, rows = _run_pass(eng, tmp_path, [rec], now=NOW)
    assert rows[0]["reason"] == "cancel_unconfirmed"
    assert feed._cancel_calls == ["oid-1"]  # exactly one try


def test_cancel_raise_pass_continues_to_next_order(tmp_path):
    feed = _RecordingFeed(cancel_raises=True)
    eng = _mk_engine(tmp_path, mode="enforce", feed=feed)
    rec1 = _record(registry_key="key-1", client_order_id="oid-1",
                   placed_at=(NOW - timedelta(hours=30)).isoformat())
    rec2 = _record(registry_key="key-2", client_order_id="oid-2",
                   placed_at=(NOW - timedelta(hours=30)).isoformat())
    _, rows = _run_pass(eng, tmp_path, [rec1, rec2], now=NOW)
    assert len(rows) == 2
    assert rows[0]["reason"] == "cancel_unconfirmed"
    assert rows[1]["registry_key"] == "key-2"


def test_only_cancel_order_on_the_feed(tmp_path):
    strat = _Strategy(attrs={"breakout_lookback": 8, "adx_period": 14}, outcome=_Sig("short"))
    # enforce + signal_invalid cancel + no other feed method ever touched
    for mode, expected in (("dry", set()), ("enforce", {"cancel_order"})):
        feed = _RecordingFeed(cancel_result=False)
        eng = _Engine(tmp_path, strategies=(strat,), families={LABEL: "killzone_adx_grid_v5"},
                      bars={"USDJPY:5": [_bar(150.0, i + 1) for i in range(40)]},
                      mode=mode, feed=feed)
        rec = _record()
        _, rows = _run_pass(eng, tmp_path, [rec], now=NOW)
        accessed = {a for a in feed._accessed if a != "cancel_order"} | set(feed._accessed)
        assert accessed == expected, f"mode={mode} accessed={feed._accessed}"


# ── Config: mode validation, yaml shape, family map ─────────────────────


@pytest.mark.parametrize("bad_mode", ["enforce ", "EXEC", "off"])
def test_enabled_bad_mode_raises(bad_mode):
    ForwardTestConfig = _imp(
        "forex_bot.adapters.ctrader.forward_test_engine"
    ).ForwardTestConfig

    with pytest.raises(ValueError):
        ForwardTestConfig(
            symbol="USDJPY",
            stale_order_check_enabled=True,
            stale_order_check_mode=bad_mode,
        )


def test_disabled_bad_mode_does_not_raise():
    ForwardTestConfig = _imp(
        "forex_bot.adapters.ctrader.forward_test_engine"
    ).ForwardTestConfig

    cfg = ForwardTestConfig(symbol="USDJPY", stale_order_check_enabled=False,
                            stale_order_check_mode="nonsense")
    assert cfg.stale_order_check_mode == "nonsense"


def test_yaml_shape_reaches_both_engine_fields():
    ForwardTestConfig = _imp(
        "forex_bot.adapters.ctrader.forward_test_engine"
    ).ForwardTestConfig

    roster_cfg = {"stale_order_check": {"enabled": True, "mode": "dry"}}
    # the launcher's exact reading expression
    enabled = bool((roster_cfg.get("stale_order_check") or {}).get("enabled", False))
    mode = str((roster_cfg.get("stale_order_check") or {}).get("mode", "dry"))
    cfg = ForwardTestConfig(symbol="USDJPY", stale_order_check_enabled=enabled,
                            stale_order_check_mode=mode)
    assert cfg.stale_order_check_enabled is True and cfg.stale_order_check_mode == "dry"


def test_family_map_covers_every_roster_entry():
    import importlib

    _build_strategies_roster = importlib.import_module(
        "forex_bot.run_wave5_paper_demo"
    )._build_strategies_roster

    roster = {
        "bar_period_minutes": 5,
        "strategies": [
            {"candidate_id": "kz-a", "family": "killzone_adx_grid_v5", "symbol": "USDJPY",
             "tf": "M5", "enabled": True, "params": {"adx_threshold": 22}},
            {"candidate_id": "dc-htf", "family": "donchian_rsi_htf_grid_v7", "symbol": "XAUUSD",
             "tf": "M15", "enabled": True, "params": {"donchian_period": 26, "htf_ema_period": 80}},
        ],
    }
    strategies, symbols, bar_minutes, tf_map = _build_strategies_roster(roster)
    labels = [s.name for s in strategies]
    # the launcher's exact building expression (card a41fe19f)
    family_map = {s.name: str(getattr(s, "family", "") or "") for s in strategies}
    assert set(family_map) == set(labels)  # EVERY entry, not only off-base-tf ones
    assert family_map["kz-a [demo-roster]"] == "killzone_adx_grid_v5"
    assert family_map["dc-htf [demo-roster]"] == "donchian_rsi_htf_grid_v7"
    assert tf_map == {"dc-htf [demo-roster]": 15}  # timeframe map keeps its old shape
    assert bar_minutes == 5


# ── Rework R1 / F1: precedence BEFORE strategy work ─────────────────────


def test_f1_rows_1_to_6_never_evaluate(tmp_path):
    """Rows 1-6 are decided with ZERO strategy evaluations, in both modes."""
    strat = _Strategy(attrs={"breakout_lookback": 8, "adx_period": 14}, record_calls=True)
    for mode in ("dry", "enforce"):
        strat.calls = []
        eng = _mk_engine(tmp_path, mode=mode)
        eng._strategies = [strat]
        eng._bars = {"USDJPY:5": [_bar(150.0, i + 1) for i in range(40)]}
        cases = [
            _record(registry_key="k1", placed_at="not-a-ts"),  # row 1
            _record(registry_key="k2", placed_at=(NOW - timedelta(seconds=3599)).isoformat()),  # row 2
            _record(registry_key="k3", client_order_id=""),  # row 3
            _record(registry_key="k4", placed_at=(NOW - timedelta(hours=25)).isoformat()),  # row 4
        ]
        _, rows = _run_pass(eng, tmp_path, cases, now=NOW)
        reasons = {r["registry_key"]: r["reason"] for r in rows}
        assert reasons["k1"] == "age_unknown"
        assert reasons["k2"] == "under_1h"
        assert reasons["k3"] == "no_broker_id"
        assert reasons["k4"] == "over_24h"
        assert strat.calls == []  # evaluate called ZERO times for rows 1-4
    # rows 5 and 6 (record absent) are pure decisions — no check input at all
    assert soc.decide_stale_order(NOW, {"placed_at": (NOW - timedelta(hours=25)).isoformat()}, None) == (
        "cancel",
        "over_24h_unregistered",
    )
    assert soc.decide_stale_order(NOW, {"placed_at": (NOW - timedelta(hours=2)).isoformat()}, None) == (
        "keep",
        "unregistered",
    )


def test_f1_eligible_record_evaluates_exactly_once(tmp_path):
    strat = _Strategy(attrs={"breakout_lookback": 8, "adx_period": 14}, record_calls=True)
    eng = _mk_engine(tmp_path, mode="dry")
    eng._strategies = [strat]
    eng._bars = {"USDJPY:5": [_bar(150.0, i + 1) for i in range(40)]}
    _, rows = _run_pass(eng, tmp_path, [_record()], now=NOW)  # age 2h: eligible
    assert rows[0]["reason"] == "signal_invalid"
    assert len(strat.calls) == 1  # exactly one evaluate


def test_f1_blocked_evaluate_does_not_delay_over_24h_cancel(tmp_path):
    """A hung evaluate on an eligible record cannot stop the over-24h
    record in the SAME pass from being decided and cancelled."""
    deadline = threading.Event()
    started = threading.Event()

    def blocking(state):
        started.set()
        deadline.wait(timeout=30)  # "blocks forever" from the pass's view
        return None

    strat = _Strategy(attrs={"breakout_lookback": 8, "adx_period": 14}, record_calls=True)
    strat.evaluate = blocking
    feed = _RecordingFeed(cancel_result=True)
    eng = _mk_engine(tmp_path, mode="enforce", feed=feed)
    eng._strategies = [strat]
    eng._bars = {"USDJPY:5": [_bar(150.0, i + 1) for i in range(40)]}
    eligible = _record(registry_key="k-eligible")
    over24 = _record(registry_key="k-over24", client_order_id="oid-24",
                     placed_at=(NOW - timedelta(hours=25)).isoformat())
    _write_registry(tmp_path, [eligible, over24])
    checks = tmp_path / "state" / soc.CHECKS_FILENAME
    result = {}

    def run():
        result["handled"] = soc.run_stale_order_pass(eng, now=NOW)

    t = threading.Thread(target=run, daemon=True)
    t.start()
    # poll: the over-24h row appears WHILE the eligible record is stuck in evaluate
    over_row = None
    for _ in range(100):
        if checks.exists():
            for line in checks.read_text().splitlines():
                row = json.loads(line)
                if row["registry_key"] == "k-over24":
                    over_row = row
        if over_row is not None and feed._cancel_calls:
            break
        time.sleep(0.05)
    assert started.wait(timeout=10)  # the blocking evaluate is (still) running
    assert over_row is not None and over_row["reason"] == "over_24h"
    assert over_row["decision"] == "cancel" and over_row["cancel_sent"] is True
    assert feed._cancel_calls == ["oid-24"]
    assert t.is_alive()  # the pass itself is still stuck on the hung evaluate
    deadline.set()
    t.join(timeout=35)


# ── Rework R1 / F2: bar-cache lock + generation identity ────────────────


class _RecordingLock:
    """Fake engine lock: records acquisitions and whether it is held."""

    def __init__(self):
        self._lock = threading.RLock()
        self.acquisitions = 0
        self.held = 0

    def __enter__(self):
        self._lock.acquire()
        self.acquisitions += 1
        self.held += 1
        return self

    def __exit__(self, *exc):
        self.held -= 1
        self._lock.release()


class _LockedBars(dict):
    """Bar store that fails if read OUTSIDE the engine lock (the copy must
    be observed inside the critical section)."""

    def __init__(self, lock, data=None):
        super().__init__(data or {})
        self._lock = lock

    def get(self, key, default=None):
        assert self._lock.held > 0, "bar-cache copy happened OUTSIDE the engine lock"
        return super().get(key, default)


_F2_PARAMS = [("M5", 5), ("M15", 15)]


@pytest.mark.parametrize("tf,minutes", _F2_PARAMS)
def test_f2_writer_during_evaluate_keeps(tmp_path, tf, minutes):
    """A bar written by a writer DURING evaluate keeps; never cancels."""
    eng = _mk_engine(tmp_path, mode="enforce")

    def spy(state):
        with eng._lock:  # any writer, under the one lock
            eng._bar_cache_generation += 1
        return None

    strat = _Strategy(attrs={"breakout_lookback": 8, "adx_period": 14}, record_calls=True)
    strat.evaluate = spy
    feed = _RecordingFeed(cancel_result=True)
    eng._market_feed = feed
    eng._strategies = [strat]
    eng._bars = {f"USDJPY:{minutes}": [_bar(150.0, i + 1) for i in range(40)]}
    _, rows = _run_pass(eng, tmp_path, [_record(timeframe=tf)], now=NOW)
    assert rows[0]["decision"] == "keep"
    assert rows[0]["reason"] == "bar_changed"
    assert feed._cancel_calls == []


@pytest.mark.parametrize("tf,minutes", _F2_PARAMS)
def test_f2_snapshot_includes_newest_closed_bar(tmp_path, tf, minutes):
    """A newer closed bar written BEFORE the snapshot is IN the snapshot:
    the check can never evaluate an older set than the engine's latest."""
    seen_lens = []
    eng = _mk_engine(tmp_path, mode="dry")
    key = f"USDJPY:{minutes}"
    bars = [_bar(150.0, i + 2) for i in range(40)]
    eng._bars = {key: bars}
    with eng._lock:  # the writer lands before the check's snapshot
        eng._bars[key] = bars + [_bar(999.0, 1)]
        eng._bar_cache_generation += 1

    def spy(state):
        seen_lens.append(len(state.bars))
        return None

    strat = _Strategy(attrs={"breakout_lookback": 8, "adx_period": 14}, record_calls=True)
    strat.evaluate = spy
    eng._strategies = [strat]
    _, rows = _run_pass(eng, tmp_path, [_record(timeframe=tf)], now=NOW)
    assert seen_lens == [41]  # evaluated the NEWEST snapshot, not an older set
    assert rows[0]["decision"] in ("keep", "cancel")  # decision made on the NEWEST bars


@pytest.mark.parametrize("tf,minutes", _F2_PARAMS)
def test_f2_unknown_identity_keeps(tmp_path, tf, minutes):
    """An unknown latest-bar identity keeps; no cancel is possible."""
    feed = _RecordingFeed(cancel_result=True)
    eng = _mk_engine(tmp_path, mode="enforce", feed=feed)
    strat = _Strategy(attrs={"breakout_lookback": 8, "adx_period": 14}, outcome=_Sig("short"))
    eng._strategies = [strat]
    eng._bars = {f"USDJPY:{minutes}": [_bar(150.0, i + 1) for i in range(40)]}
    eng._bar_cache_generation = None  # identity unknown to the engine
    _, rows = _run_pass(eng, tmp_path, [_record(timeframe=tf)], now=NOW)
    assert rows[0]["decision"] == "keep"
    assert rows[0]["reason"] == "bar_identity_unknown"
    assert feed._cancel_calls == []


@pytest.mark.parametrize("tf,minutes", _F2_PARAMS)
def test_f2_unchanged_identity_matching_signal_keeps(tmp_path, tf, minutes):
    eng = _mk_engine(tmp_path, mode="dry")
    strat = _Strategy(attrs={"breakout_lookback": 8, "adx_period": 14}, outcome=_Sig("long"))
    eng._strategies = [strat]
    eng._bars = {f"USDJPY:{minutes}": [_bar(150.0, i + 1) for i in range(40)]}
    gen_before = eng._bar_cache_generation
    _, rows = _run_pass(eng, tmp_path, [_record(timeframe=tf)], now=NOW)
    assert rows[0]["reason"] == "signal_valid"
    assert eng._bar_cache_generation == gen_before  # identity unchanged


@pytest.mark.parametrize("tf,minutes", _F2_PARAMS)
def test_f2_unchanged_identity_no_signal_cancels(tmp_path, tf, minutes):
    feed = _RecordingFeed(cancel_result=True)
    eng = _mk_engine(tmp_path, mode="enforce", feed=feed)
    strat = _Strategy(attrs={"breakout_lookback": 8, "adx_period": 14}, outcome=_Sig("short"))
    eng._strategies = [strat]
    eng._bars = {f"USDJPY:{minutes}": [_bar(150.0, i + 1) for i in range(40)]}
    _, rows = _run_pass(eng, tmp_path, [_record(timeframe=tf)], now=NOW)
    assert rows[0]["decision"] == "cancel" and rows[0]["reason"] == "signal_invalid"
    assert rows[0]["cancel_sent"] is True
    assert feed._cancel_calls == ["oid-1"]


@pytest.mark.parametrize("tf,minutes", _F2_PARAMS)
def test_f2_copy_under_lock_not_during_evaluate(tmp_path, tf, minutes):
    """The reader acquires the engine lock around the copy AND the identity
    recheck, and the lock is NOT held while evaluate runs."""
    lock = _RecordingLock()
    acquisitions_at_evaluate = []

    def spy(state):
        acquisitions_at_evaluate.append(lock.held)
        assert lock.held == 0, "engine lock is held during evaluate"
        return None

    strat = _Strategy(attrs={"breakout_lookback": 8, "adx_period": 14}, record_calls=True)
    strat.evaluate = spy
    eng = _mk_engine(tmp_path, mode="dry")
    eng._lock = lock
    eng._bars = _LockedBars(lock, {f"USDJPY:{minutes}": [_bar(150.0, i + 1) for i in range(40)]})
    eng._strategies = [strat]
    _, rows = _run_pass(eng, tmp_path, [_record(timeframe=tf)], now=NOW)
    assert rows[0]["reason"] == "signal_invalid"
    # one critical section for the copy, one for the identity recheck
    assert lock.acquisitions >= 2
    assert acquisitions_at_evaluate == [0]


def test_f2_writer_without_lock_is_detected():
    """Both bar-cache writers acquire the engine lock themselves: a writer
    invoked without the caller holding the lock is recorded and detected."""
    import importlib

    fte = importlib.import_module("forex_bot.adapters.ctrader.forward_test_engine")
    lock = _RecordingLock()
    eng = fte.ForwardTestEngine.__new__(fte.ForwardTestEngine)
    eng._lock = lock
    eng._bars = {}
    eng._bar_cache_generation = 0
    eng._config = types.SimpleNamespace(max_bars_per_symbol=500)
    eng._health = types.SimpleNamespace(bars_built=0, ticks_received=7)
    eng._last_bar_built_at = 0.0
    eng._ticks_at_last_bar_built = 0
    eng._store_bar("USDJPY:5", _bar(150.0))
    assert lock.acquisitions == 1  # _store_bar took the lock ITSELF
    assert eng._bar_cache_generation == 1
    eng.preload_bars("USDJPY", 5, [_bar(151.0, i + 1) for i in range(10)])
    assert lock.acquisitions == 2  # preload_bars took the lock ITSELF
    assert eng._bar_cache_generation == 2
    assert lock.held == 0


def test_f2_blocked_evaluate_does_not_block_bar_write():
    """Live-loop property: a hung evaluate cannot stall a bar write."""
    deadline = threading.Event()
    started = threading.Event()

    def blocking(state):
        started.set()
        deadline.wait(timeout=30)
        return None

    import importlib

    fte = importlib.import_module("forex_bot.adapters.ctrader.forward_test_engine")
    eng = fte.ForwardTestEngine.__new__(fte.ForwardTestEngine)
    eng._lock = threading.RLock()
    eng._bars = {"USDJPY:5": [_bar(150.0, i + 1) for i in range(40)]}
    eng._bar_cache_generation = 0
    eng._config = types.SimpleNamespace(bar_period_minutes=5, max_bars_per_symbol=500)
    eng._health = types.SimpleNamespace(bars_built=0, ticks_received=7)
    eng._last_bar_built_at = 0.0
    eng._ticks_at_last_bar_built = 0
    eng._strategies = []
    eng._strategy_families = {}
    strat = _Strategy(attrs={"breakout_lookback": 8, "adx_period": 14}, record_calls=True)
    strat.evaluate = blocking
    eng._strategies = [strat]
    eng._strategy_families = {LABEL: "killzone_adx_grid_v5"}
    rec = _record()
    result = {}
    t = threading.Thread(target=lambda: result.update(r=soc.signal_check(eng, rec)), daemon=True)
    t.start()
    assert started.wait(timeout=10)  # evaluate is running (lock free)
    # a writer accepts a new bar while evaluate is blocked:
    eng._store_bar("USDJPY:5", _bar(151.0))
    assert eng._bar_cache_generation == 1  # the write went through
    deadline.set()
    t.join(timeout=35)
    assert result["r"]["status"] == "bar_changed"  # the check saw the write and keeps


# ── Rework R1 / F3: independent second-line guard coverage ──────────────


def test_g2_flag_off_reads_no_registry_and_writes_no_row(tmp_path, monkeypatch):
    """G2 (independent observable): with the flag off there is no registry
    read and no checks row — not merely no thread object."""
    import importlib

    fte = importlib.import_module("forex_bot.adapters.ctrader.forward_test_engine")

    class _InlineThread:
        def __init__(self, target=None, name=None, daemon=None, **kw):
            self.target = target

        def start(self):
            self.target()  # run synchronously: any started thread does its work

    reads = {"n": 0}

    def fake_pass(e, **kw):
        # stand-in for the real pass: it reads the registry and writes a row
        reads["n"] += 1
        d = tmp_path / "state"
        d.mkdir(parents=True, exist_ok=True)
        with open(d / soc.CHECKS_FILENAME, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"reason": "leaked", "mode": "dry"}) + "\n")
        e._stop_stale_order_check.set()  # bound the loop under any defect
        return 1

    monkeypatch.setattr(soc, "run_stale_order_pass", fake_pass)
    monkeypatch.setattr(fte.threading, "Thread", _InlineThread)
    eng = fte.ForwardTestEngine.__new__(fte.ForwardTestEngine)
    monkeypatch.setattr(type(eng), "_seconds_to_next_hour", staticmethod(lambda now=None: 0.01))
    eng._config = types.SimpleNamespace(
        stale_order_check_enabled=False,
        stale_order_check_mode="dry",
        ladder_state_path=str(tmp_path / "state" / "ladder.json"),
    )
    eng._stop_stale_order_check = threading.Event()
    eng._stale_order_check_thread = None
    _write_registry(tmp_path, [_record()])  # a record EXISTS and would be handled
    eng._maybe_start_stale_order_check()  # flag off: must not read, must not row
    assert reads["n"] == 0  # no registry read (no pass ran)
    assert not (tmp_path / "state" / soc.CHECKS_FILENAME).exists()  # no row written
    assert eng._stale_order_check_thread is None


def test_g5_decoy_would_change_decision_but_check_still_cancels(tmp_path):
    """G5 (independent observable): the forming-bar decoy WOULD flip the
    decision to keep (it carries a matching signal), yet the decision
    stays cancel — the decoy never influenced the outcome."""
    feed = _RecordingFeed(cancel_result=True)
    eng = _mk_engine(tmp_path, mode="enforce", feed=feed)
    eng._current_bar = {"USDJPY:5": _bar(999.0)}  # decoy: signal-carrying forming bar

    def decoy_signal(state):
        if any(b.close == 999.0 for b in state.bars):
            return _Sig("long")  # matches the record: would flip to signal_valid
        return None

    strat = _Strategy(attrs={"breakout_lookback": 8, "adx_period": 14}, record_calls=True)
    strat.evaluate = decoy_signal
    eng._strategies = [strat]
    eng._bars = {"USDJPY:5": [_bar(150.0, i + 1) for i in range(40)]}
    _, rows = _run_pass(eng, tmp_path, [_record()], now=NOW)
    assert rows[0]["decision"] == "cancel" and rows[0]["reason"] == "signal_invalid"
    assert rows[0]["cancel_sent"] is True
    assert feed._cancel_calls == ["oid-1"]


def test_g6_next_cycle_still_runs_after_failed_cycle(tmp_path, monkeypatch):
    """G6 (independent observable): the cycle AFTER a failed one runs and
    produces its row — containment is observable in the loop's output.

    Rework R2/F3: THIS test contains the first cycle's exception ITSELF
    (catching at the call site), so the named test's escaped-exception
    observable is unavailable to it: under the try/except containment
    defect the ONLY thing that can fail here is the absent second-cycle
    marker. With the clean implementation the loop survives cycle 1 and
    cycle 2 writes its marker.
    """
    import importlib

    fte = importlib.import_module("forex_bot.adapters.ctrader.forward_test_engine")
    eng = fte.ForwardTestEngine.__new__(fte.ForwardTestEngine)
    eng._stop_stale_order_check = threading.Event()
    calls = {"n": 0}
    marker = tmp_path / "second-cycle-row.txt"

    def fake_pass(e, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("first cycle exploded")
        marker.write_text("cycle-2 ran\n")
        eng._stop_stale_order_check.set()
        return 0

    monkeypatch.setattr(soc, "run_stale_order_pass", fake_pass)
    monkeypatch.setattr(
        type(eng), "_seconds_to_next_hour", staticmethod(lambda now=None: 0.01)
    )
    # Rework R2/F3: contain the first cycle's exception HERE so this test
    # fails for its OWN reason (the missing second-cycle marker), never by
    # sharing the named test's escaped-exception observable.
    try:
        eng._stale_order_check_loop()  # must not raise (clean impl)
    except RuntimeError as first_cycle:
        # Containment defect present: the loop died on cycle 1. Swallow it;
        # the assertions below must now fail on the SECOND-CYCLE observable.
        del first_cycle
    assert calls["n"] == 2
    assert marker.exists() and marker.read_text() == "cycle-2 ran\n"


# ── Rework R2 / F1: real elapsed age, never a truncated integer ─────────


class _CountingBars(dict):
    """Bar cache whose ``get`` is recorded (F1: zero reads for over-24h)."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.gets = 0

    def get(self, key, default=None):
        self.gets += 1
        return super().get(key, default)


def test_f1_fractional_ages_decide_from_real_seconds(tmp_path):
    """F1: one age classifier on REAL seconds decides eligibility AND the
    table. >86400.0 s (whatever the fraction) → over_24h with ZERO
    evaluate calls and ZERO bar-cache reads; 3600.0 and 86400.0 exactly
    stay inside the signal-check interval; 3599.999 is under_1h."""
    cases = [
        (3599.999, 0, "under_1h"),
        (3600.0, 1, "signal_valid"),
        (86399.999, 1, "signal_valid"),
        (86400.0, 1, "signal_valid"),
        (86400.001, 0, "over_24h"),
        (86400.5, 0, "over_24h"),
    ]
    for mode in ("dry", "enforce"):
        for seconds, expected_evals, expected_reason in cases:
            strat = _Strategy(attrs={"breakout_lookback": 8, "adx_period": 14},
                              outcome=_Sig("long"))
            eng = _mk_engine(tmp_path, mode=mode)
            eng._strategies = [strat]
            bars = _CountingBars(
                {"USDJPY:5": [_bar(150.0, i + 1) for i in range(40)]}
            )
            eng._bars = bars
            rec = _record(
                registry_key=f"k-{mode}-{seconds}",
                client_order_id=f"oid-{mode}-{seconds}",
                placed_at=(NOW - timedelta(seconds=seconds)).isoformat(),
            )
            _, rows = _run_pass(eng, tmp_path, [rec], now=NOW)
            assert len(rows) == 1, (mode, seconds)
            assert rows[0]["reason"] == expected_reason, (mode, seconds, rows)
            assert len(strat.calls) == expected_evals, (mode, seconds, strat.calls)
            assert bars.gets == (1 if expected_evals else 0), (mode, seconds, bars.gets)


def test_f1_pass_ordering_sends_over_24h_first(tmp_path):
    """F1 (via _is_over_24h on the same classifier): a fraction over 24 h
    is ordered FIRST and never reaches the strategy."""
    overdue_frac = _record(
        registry_key="k-over", client_order_id="oid-over",
        placed_at=(NOW - timedelta(seconds=86400.5)).isoformat(),
    )
    eligible = _record(
        registry_key="k-elig", client_order_id="oid-elig",
        placed_at=(NOW - timedelta(seconds=86400.0)).isoformat(),
    )
    strat = _Strategy(attrs={"breakout_lookback": 8, "adx_period": 14},
                      outcome=_Sig("long"))
    eng = _mk_engine(tmp_path, mode="dry")
    eng._strategies = [strat]
    eng._bars = {"USDJPY:5": [_bar(150.0, i + 1) for i in range(40)]}
    assert soc._is_over_24h(overdue_frac, NOW) is True
    assert soc._is_over_24h(eligible, NOW) is False
    _, rows = _run_pass(eng, tmp_path, [eligible, overdue_frac], now=NOW)
    assert [r["registry_key"] for r in rows] == ["k-over", "k-elig"]
    assert rows[0]["reason"] == "over_24h"
    assert rows[1]["reason"] == "signal_valid"


# ── Rework R2 / F2: evaluate never runs under the engine lock ───────────


def _r2_engine(tmp_path, mode="dry", timeout=0.3, **kw):
    """Fake engine carrying the REAL ownership tracker lock + the worker
    timeout field, exactly what signal_check reads."""
    from forex_bot.adapters.ctrader.forward_test_engine import _OwnedRLock

    eng = _mk_engine(tmp_path, mode=mode, **kw)
    eng._lock = _OwnedRLock()
    eng._config.stale_order_evaluate_timeout = timeout
    return eng


def test_owned_rlock_records_and_clears_ownership():
    """F2 tracker: ownership recorded on the outermost acquire, survives
    nested acquires, cleared on the outermost release; another thread
    never sees ownership while the first holds it."""
    from forex_bot.adapters.ctrader.forward_test_engine import _OwnedRLock

    lock = _OwnedRLock()
    other_saw = {}

    with lock:  # outermost
        assert lock.is_owned_by_current_thread() is True
        with lock:  # nested by the same thread
            assert lock.is_owned_by_current_thread() is True
        assert lock.is_owned_by_current_thread() is True  # still owned

        def other():
            other_saw["owned"] = lock.is_owned_by_current_thread()

        t = threading.Thread(target=other)
        t.start()
        t.join(timeout=5)
        assert other_saw["owned"] is False
    assert lock.is_owned_by_current_thread() is False  # cleared
    # re-acquirable and re-tracked after the outermost release
    with lock:
        assert lock.is_owned_by_current_thread() is True


def test_owned_rlock_blocks_other_threads_like_an_rlock():
    from forex_bot.adapters.ctrader.forward_test_engine import _OwnedRLock

    lock = _OwnedRLock()
    acquired = {}
    release = threading.Event()
    ready = threading.Event()

    def blocker():
        with lock:
            ready.set()
            release.wait(timeout=10)

    t = threading.Thread(target=blocker, daemon=True)
    t.start()
    assert ready.wait(timeout=10)  # the other thread owns the lock now

    def try_acquire():
        acquired["got"] = lock.acquire(blocking=True, timeout=0.2)
        if acquired["got"]:
            lock.release()

    t2 = threading.Thread(target=try_acquire)
    t2.start()
    t2.join(timeout=10)
    assert acquired["got"] is False  # blocked while owned: RLock semantics
    release.set()
    t.join(timeout=10)


def test_f2_lock_owner_gets_keep_without_evaluation(tmp_path):
    """F2: signal_check called from INSIDE `with engine._lock:` on a test
    thread → evaluate called ZERO times, status is the ownership keep."""
    eng = _r2_engine(tmp_path)
    strat = _Strategy(attrs={"breakout_lookback": 8, "adx_period": 14},
                      outcome=_Sig("long"), record_calls=True)
    eng._strategies = [strat]
    eng._bars = {"USDJPY:5": [_bar(150.0, i + 1) for i in range(40)]}
    result = {}

    def inside():
        with eng._lock:
            result["r"] = soc.signal_check(eng, _record())

    t = threading.Thread(target=inside)
    t.start()
    t.join(timeout=10)
    assert not t.is_alive()
    assert result["r"]["status"] == "lock_owned"
    assert strat.calls == []  # evaluate never ran for that record


def test_f2_pass_thread_evaluates_off_lock_on_the_shared_worker(tmp_path):
    """F2 production path: on the pass thread evaluate RUNS, the strategy
    records is_owned_by_current_thread() == False, and it executes on the
    ONE shared worker thread — never on the pass thread, never owned."""
    eng = _r2_engine(tmp_path)
    observed = {}

    def recording_evaluate(state):
        observed["owned"] = eng._lock.is_owned_by_current_thread()
        observed["thread"] = threading.current_thread().name
        return _Sig("long")

    strat = _Strategy(attrs={"breakout_lookback": 8, "adx_period": 14},
                      record_calls=True)
    strat.evaluate = recording_evaluate
    eng._strategies = [strat]
    eng._bars = {"USDJPY:5": [_bar(150.0, i + 1) for i in range(40)]}
    _, rows = _run_pass(eng, tmp_path, [_record()], now=NOW)
    assert rows[0]["reason"] == "signal_valid"
    assert observed["owned"] is False
    assert observed["thread"] == soc.StrategyEvaluateWorker.THREAD_NAME


def test_f2_blocked_evaluate_cannot_block_bar_path_or_next_record(tmp_path):
    """F2: with evaluate blocked on the worker — (a) the REAL engine
    _store_bar completes on another thread; (b) a second record in the
    same pass gets the irrevocable busy keep WITHOUT waiting for the
    bound; (c) after the timeout the record is an irrevocable keep; (d) a
    LATE result cannot commit: no row, no journal line, no state change;
    the abandoned cell is discarded."""
    from forex_bot.adapters.ctrader.forward_test_engine import ForwardTestEngine, _OwnedRLock

    eng = _r2_engine(tmp_path, mode="dry", timeout=0.3)
    release = threading.Event()
    started = threading.Event()

    def blocking_evaluate(state):
        started.set()
        release.wait(timeout=30)

    strat = _Strategy(attrs={"breakout_lookback": 8, "adx_period": 14},
                      record_calls=True)
    strat.evaluate = blocking_evaluate
    eng._strategies = [strat]
    eng._bars = {"USDJPY:5": [_bar(150.0, i + 1) for i in range(40)]}
    rec1 = _record(registry_key="k-1", client_order_id="oid-1")
    rec2 = _record(registry_key="k-2", client_order_id="oid-2")
    handled, rows = _run_pass(eng, tmp_path, [rec1, rec2], now=NOW)
    assert started.wait(timeout=10)  # evaluate is running on the worker
    assert handled == 2
    assert rows[0]["reason"] == "evaluate_timeout"  # (c) irrevocable keep
    assert rows[1]["reason"] == "evaluate_busy"  # (b) no wait for the bound

    # (a) the REAL _store_bar, on another thread, while evaluate is blocked
    def _integrity(bar):
        # run the REAL integrity gate (it reads only the bar)
        ForwardTestEngine._assert_bar_integrity(object.__new__(ForwardTestEngine), bar)

    writer_engine = types.SimpleNamespace(
        _assert_bar_integrity=_integrity,
        _lock=eng._lock,
        _bars=eng._bars,
        _bar_cache_generation=0,
        _health=types.SimpleNamespace(bars_built=0, ticks_received=0),
        _config=types.SimpleNamespace(max_bars_per_symbol=500),
        _last_bar_built_at=0.0,
        _ticks_at_last_bar_built=0,
    )
    wrote = {}

    def writer():
        ForwardTestEngine._store_bar(writer_engine, "USDJPY:5", _bar(151.0))
        wrote["gen"] = writer_engine._bar_cache_generation

    t = threading.Thread(target=writer)
    t0 = time.monotonic()
    t.start()
    t.join(timeout=10)
    assert not t.is_alive(), "_store_bar was blocked by a stuck evaluator"
    assert time.monotonic() - t0 < 5
    assert wrote["gen"] == 1  # the write went through

    # (d) release the blocked evaluate AFTER the timeout: late result must
    # commit nothing — no new row, no journal line, no further generation bump.
    checks_path = tmp_path / "state" / soc.CHECKS_FILENAME
    lines_before = len(checks_path.read_text().splitlines())
    release.set()
    time.sleep(0.5)  # give the worker time to produce its late result
    assert len(checks_path.read_text().splitlines()) == lines_before == 2
    assert len(rows) == 2  # rows captured before release stay the verdict
    assert writer_engine._bar_cache_generation == 1  # no engine state change


def test_f2_worker_thread_does_not_accumulate(tmp_path):
    """F2: after three timed-out records the engine holds at most ONE live
    worker thread — never one thread per record."""
    eng = _r2_engine(tmp_path, timeout=0.2)
    release = threading.Event()
    calls = {"n": 0}

    def blocking_evaluate(state):
        calls["n"] += 1
        release.wait(timeout=30)
        release.clear()
        return None

    strat = _Strategy(attrs={"breakout_lookback": 8, "adx_period": 14},
                      record_calls=True)
    strat.evaluate = blocking_evaluate
    eng._strategies = [strat]
    eng._bars = {"USDJPY:5": [_bar(150.0, i + 1) for i in range(40)]}
    records = [
        _record(registry_key=f"k-{i}", client_order_id=f"oid-{i}")
        for i in range(3)
    ]
    first_thread = None
    for _ in range(3):
        _run_pass(eng, tmp_path, records, now=NOW)
        release.set()
        time.sleep(0.3)  # let the worker finish and release the slot
        release.clear()
        worker = eng._stale_evaluate_worker
        assert worker is not None and worker.live_thread_count() == 1
        if first_thread is None:
            first_thread = worker._thread
        assert worker._thread is first_thread  # the SAME one thread reused
    assert calls["n"] == 3


def test_f2_stop_returns_with_blocked_evaluator():
    """F2: worker.stop() ends the worker without blocking on a hung
    evaluator (bounded join; daemon thread)."""
    release = threading.Event()
    started = threading.Event()
    worker = soc.StrategyEvaluateWorker()

    def hung():
        started.set()
        release.wait(timeout=60)

    status, _ = worker.submit(hung, timeout=10.0)
    assert status == "timeout"  # evaluator still blocked at the bound
    assert started.wait(timeout=10)
    assert worker.submit(hung, timeout=0.2)[0] == "busy"  # slot still taken
    t0 = time.monotonic()
    worker.stop(join_timeout=0.5)
    assert time.monotonic() - t0 < 5  # bounded even with a hung evaluator
    release.set()


def test_f2_stop_is_bounded_with_a_truly_blocked_evaluate(tmp_path):
    """F2 (engine path): _stop_stale_order_check_thread returns within its
    bound while an evaluate is still blocked on the worker."""
    eng = _r2_engine(tmp_path, timeout=0.2)
    release = threading.Event()
    started = threading.Event()

    def blocking(state):
        started.set()
        release.wait(timeout=60)

    strat = _Strategy(attrs={"breakout_lookback": 8, "adx_period": 14},
                      record_calls=True)
    strat.evaluate = blocking
    eng._strategies = [strat]
    eng._bars = {"USDJPY:5": [_bar(150.0, i + 1) for i in range(40)]}
    _, rows = _run_pass(eng, tmp_path, [_record()], now=NOW)
    assert rows[0]["reason"] == "evaluate_timeout"
    assert started.wait(timeout=10)  # evaluator still blocked on the worker
    from forex_bot.adapters.ctrader.forward_test_engine import ForwardTestEngine

    try:
        eng._stop_stale_order_check = threading.Event()
        eng._stale_order_check_thread = None
        t0 = time.monotonic()
        ForwardTestEngine._stop_stale_order_check_thread(eng)
        assert time.monotonic() - t0 < 10  # bounded by the worker's join
        assert eng._stale_evaluate_worker is None  # worker released
    finally:
        release.set()
