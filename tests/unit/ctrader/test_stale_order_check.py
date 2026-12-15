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
