"""Card ea7a2d6b (AC4) — trade_logger close-row provenance pins.

``TradeLogger.log_position_closed`` already accepted a ``strategy_id``
kwarg, but the engine's live close seam never passed one — the close-time
signal-id resolution defect meant every closed CSV row carried the empty
default. These pins hold:

  * a close row with an explicit strategy_id carries it in the CSV
    ``strategy_id`` column (per-row provenance surface);
  * the default (no strategy_id) stays "" — back-compat unchanged;
  * the FILENAME stem stays the construction-time strategy name (the
    roster-joined string, NAME_MAX-capped per card 7b5f6e0e) while the
    per-row column carries the per-close id — filename and provenance are
    different surfaces (T0 postmortem §5, "joined id" root-cause note).

Fixture-driven, tmp paths only.
"""

from __future__ import annotations

import csv
import sys
from pathlib import Path
from types import SimpleNamespace

WORKTREE = Path.cwd()
SRC_FOREX_BOT = WORKTREE / "src" / "forex_bot"
if str(SRC_FOREX_BOT) not in sys.path:
    sys.path.insert(0, str(SRC_FOREX_BOT))

from adapters.ctrader.trade_logger import TradeLogger  # noqa: E402


def _closed_position(position_id="306851502", symbol="EURUSD"):
    """Minimal duck-typed Position (the seam record shape)."""
    return SimpleNamespace(
        position_id=position_id,
        symbol=symbol,
        direction=SimpleNamespace(value="LONG"),
        volume=0.5,
        entry_price=1.3103,
        stop_loss=1.3050,
        take_profit=1.3200,
        closed_price=1.3155,
        closed_pnl=0.0,
        comment="broker_close",
    )


def _read_rows(log_dir: Path):
    files = sorted(log_dir.glob("*.csv"))
    assert len(files) == 1, f"expected one CSV, got {files}"
    with files[0].open(newline="") as f:
        return list(csv.DictReader(f))


def test_close_row_carries_resolved_strategy_id(tmp_path: Path):
    logger = TradeLogger(log_dir=str(tmp_path), strategy_name="roster-joined+stem")
    logger.log_position_closed(
        _closed_position(), strategy_id="dc-rsi-m5-eurusd-g1_1795000000.0"
    )
    rows = _read_rows(tmp_path)
    assert len(rows) == 1
    row = rows[0]
    assert row["status"] == "closed"
    assert row["strategy_id"] == "dc-rsi-m5-eurusd-g1_1795000000.0"
    assert row["symbol"] == "EURUSD"
    assert row["trade_id"] == "306851502"
    assert row["exit_price"] == "1.3155"


def test_close_row_default_strategy_id_stays_empty(tmp_path: Path):
    logger = TradeLogger(log_dir=str(tmp_path), strategy_name="roster")
    logger.log_position_closed(_closed_position())
    rows = _read_rows(tmp_path)
    assert rows[0]["strategy_id"] == ""


def test_filename_stem_is_construction_name_rows_carry_per_close_id(tmp_path: Path):
    """Two closes with different resolved ids land in the SAME roster-named
    file, each carrying its own strategy_id column value."""
    logger = TradeLogger(log_dir=str(tmp_path), strategy_name="kz-adx+dc-rsi")
    logger.log_position_closed(
        _closed_position(position_id="1", symbol="EURUSD"),
        strategy_id="sig-eurusd_111",
    )
    logger.log_position_closed(
        _closed_position(position_id="2", symbol="USDJPY"),
        strategy_id="sig-usdjpy_222",
    )
    rows = _read_rows(tmp_path)
    assert [r["strategy_id"] for r in rows] == ["sig-eurusd_111", "sig-usdjpy_222"]
    assert [r["symbol"] for r in rows] == ["EURUSD", "USDJPY"]
    name = sorted(tmp_path.glob("*.csv"))[0].name
    assert name.startswith("kz-adx+dc-rsi_")
