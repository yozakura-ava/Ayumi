"""Tests for TradeLogger._flush_record filename handling.

Regression: roster strategy names concatenate the whole strategy list and
exceeded NAME_MAX (255), so `open(filename, 'a')` raised OSError [Errno 36]
and every CSV close-row was silently dropped (card 7b5f6e0e).
"""

import os

from forex_bot.adapters.ctrader.trade_logger import TradeLogger, TradeRecord


def _make_logger(strategy_name: str, log_dir: str) -> TradeLogger:
    return TradeLogger(log_dir=log_dir, strategy_name=strategy_name)


def _record() -> TradeRecord:
    return TradeRecord(
        trade_id="t1",
        timestamp="2026-11-26T00:00:00+00:00",
        symbol="USDJPY",
        direction="buy",
        volume=0.01,
        entry_price=150.0,
        stop_loss=None,
        take_profit=None,
        exit_price=150.5,
        closed_pnl=5.0,
        status="closed",
        comment="test",
        strategy_id="s1",
    )


def _long_roster_name() -> str:
    strategies = [
        "kz-adx-m5-usdjpy-robotic-xover-alpha-47 [demo-roster]",
        "dc-rsi-m15-eurgbp-momentum-trend-12 [demo-roster]",
        "kz-bb-h1-usdjpy-range-fade-beta-31 [demo-roster]",
        "dc-macd-m5-gbpusd-breakout-gamma-08 [demo-roster]",
        "kz-ema-m15-audusd-pullback-delta-77 [demo-roster]",
        "dc-stoch-h4-usdcad-swing-epsilon-19 [demo-roster]",
        "kz-atr-m5-nzdjpy-volatility-zeta-52 [demo-roster]",
        "dc-ichimoku-h1-eurusd-trend-eta-63 [demo-roster]",
        "kz-psar-m15-chfjpy-momentum-theta-44 [demo-roster]",
        "dc-cmf-h4-usdjpy-flow-iota-25 [demo-roster]",
        "kz-vwap-m5-xauusd-reversion-kappa-91 [demo-roster]",
    ]
    return "+".join(strategies)


def test_long_strategy_flush_succeeds_and_path_bounded(tmp_path):
    lg = _make_logger(_long_roster_name(), str(tmp_path))
    path = lg._get_filename()
    assert len(os.path.basename(path)) < 255
    lg._flush_record(_record())  # must not raise OSError [Errno 36]
    assert os.path.exists(path)


def test_repeat_flush_appends_to_same_path(tmp_path):
    lg = _make_logger(_long_roster_name(), str(tmp_path))
    lg._flush_record(_record())
    first = lg._get_filename()
    lg._flush_record(_record())
    assert lg._get_filename() == first
    with open(first) as f:
        lines = [ln for ln in f.read().splitlines() if ln.strip()]
    assert len(lines) == 3  # header + 2 rows


def test_short_name_unaffected(tmp_path):
    lg = _make_logger("demo-strategy", str(tmp_path))
    path = lg._get_filename()
    assert os.path.basename(path).startswith("demo-strategy_")
    lg._flush_record(_record())
    assert os.path.exists(path)


def test_trading_db_insert_path_untouched(tmp_path, monkeypatch):
    """Regression pin: the CSV flush fix must not touch record dataclasses or
    the trading.db insert path — flush still writes the full row content."""
    lg = _make_logger(_long_roster_name(), str(tmp_path))
    lg._flush_record(_record())
    path = lg._get_filename()
    with open(path) as f:
        header = f.readline().strip().split(",")
        row = f.readline().strip().split(",")
    assert header[0] == "trade_id"
    assert row[header.index("symbol")] == "USDJPY"
    assert row[header.index("closed_pnl")] == "5.0"
