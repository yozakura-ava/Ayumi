"""Card 0b27abc1 — scripts/close_broker_position.py unit tests.

Exit taxonomy + helpers, with FAKE IPC clients (no real socket anywhere).
RULE #1: the script must never import a direct-connect cTrader client —
guarded here by source inspection.
"""

from __future__ import annotations

import pytest

import close_broker_position as cbp
from ctrader_broker.errors import (
    BrokerProtocolError,
    BrokerUnavailableError,
)


# ── Constants: the exit taxonomy the card pins ────────────────────────────


def test_exit_taxonomy_constants() -> None:
    assert cbp.EXIT_OK == 0
    assert cbp.EXIT_BAD_ARGS == 2
    assert cbp.EXIT_BROKER_UNAVAILABLE == 3
    assert cbp.EXIT_POSITION_NOT_FOUND == 4
    assert cbp.EXIT_CLOSE_FAILED == 5
    assert cbp.EXIT_STILL_PRESENT == 6


# ── Arg parsing + validation ──────────────────────────────────────────────


def test_build_parser_requires_position_and_volume() -> None:
    parser = cbp.build_parser()
    with pytest.raises(SystemExit) as exc:
        parser.parse_args([])
    assert exc.value.code == 2  # argparse's bad-usage exit == EXIT_BAD_ARGS
    with pytest.raises(SystemExit):
        parser.parse_args(["--position-id", "777"])  # volume missing
    with pytest.raises(SystemExit):
        parser.parse_args(["--volume-lots", "0.01"])  # position missing


def test_build_parser_defaults() -> None:
    args = cbp.build_parser().parse_args(
        ["--position-id", "777", "--volume-lots", "0.01"]
    )
    assert args.socket is None  # resolves via env → default at runtime
    assert args.wait_seconds == 30.0
    assert args.symbol is None  # r3: optional; auto-fed from the row

    args_sym = cbp.build_parser().parse_args(
        ["--position-id", "777", "--volume-lots", "0.01", "--symbol", "eurusd"]
    )
    assert args_sym.symbol == "eurusd"


@pytest.mark.parametrize(
    "argv",
    [
        ["--position-id", "0", "--volume-lots", "0.01"],
        ["--position-id", "-5", "--volume-lots", "0.01"],
        ["--position-id", "777", "--volume-lots", "0"],
        ["--position-id", "777", "--volume-lots", "-0.01"],
        ["--position-id", "777", "--volume-lots", "0.01",
         "--wait-seconds", "0"],
    ],
)
def test_validate_args_rejects_bad_shape(argv) -> None:
    args = cbp.build_parser().parse_args(argv)
    assert cbp.validate_args(args) == cbp.EXIT_BAD_ARGS


def test_validate_args_accepts_good_shape() -> None:
    args = cbp.build_parser().parse_args(
        ["--position-id", "777", "--volume-lots", "0.01",
         "--wait-seconds", "5"]
    )
    assert cbp.validate_args(args) is None


def test_resolve_socket_precedence(monkeypatch) -> None:
    monkeypatch.delenv(cbp.SOCKET_ENV, raising=False)
    assert cbp.resolve_socket(None) == cbp.DEFAULT_SOCKET
    monkeypatch.setenv(cbp.SOCKET_ENV, "/tmp/from-env.sock")
    assert cbp.resolve_socket(None) == "/tmp/from-env.sock"
    assert cbp.resolve_socket("/tmp/from-cli.sock") == "/tmp/from-cli.sock"


# ── Position helpers ──────────────────────────────────────────────────────


def test_find_position() -> None:
    """Real wire shape (rin BLOCKER-1): the broker relay sends
    str(positionId) and Decimal-safe str volume_lots."""
    payload = {"count": 2, "positions": [
        {"position_id": "1", "volume_lots": "0.05"},
        {"position_id": "777", "volume_lots": "0.01"},
    ]}
    assert cbp.find_position(payload, 777) == {
        "position_id": "777", "volume_lots": "0.01"}
    assert cbp.find_position(payload, 999) is None
    assert cbp.find_position({}, 777) is None
    assert cbp.find_position({"positions": "junk"}, 777) is None


def test_find_position_skips_unmatchable_rows() -> None:
    """rin BLOCKER-1 negative control: an int-keyed WRONG-id row and
    unparseable position_id rows are skipped — never matched, never a
    crash of the whole scan."""
    payload = {"count": 5, "positions": [
        {"position_id": "776", "volume_lots": "0.05"},   # wrong id (str)
        {"position_id": 888, "volume_lots": "0.05"},     # int-keyed, wrong id
        {"position_id": "junk", "volume_lots": "0.05"},  # unparseable str
        {"position_id": None, "volume_lots": "0.05"},    # unparseable None
        {"position_id": ["777"], "volume_lots": "0.05"},  # junk shape
    ]}
    assert cbp.find_position(payload, 777) is None


def test_volume_matches_decimal_safe() -> None:
    assert cbp.volume_matches({"volume_lots": "0.01"}, 0.01) is True
    assert cbp.volume_matches({"volume_lots": 0.01}, 0.01) is True
    assert cbp.volume_matches({"volume_lots": "0.10"}, 0.01) is False
    assert cbp.volume_matches({"volume_lots": None}, 0.01) is False
    assert cbp.volume_matches({}, 0.01) is False


def test_volume_matches_tolerates_float_noise() -> None:
    assert cbp.volume_matches(
        {"volume_lots": 0.01}, 0.01 + 1e-12
    ) is True  # repr noise only, not a real mismatch
    assert cbp.volume_matches({"volume_lots": 0.02}, 0.01) is False


# ── Symbol resolution (card 0b27abc1 r3) ──────────────────────────────


def test_effective_symbol_cli_wins() -> None:
    assert cbp.effective_symbol("xau/usd", {"symbol": "EURUSD"}) == "XAUUSD"


def test_effective_symbol_row_autofeed() -> None:
    """No CLI flag: a REAL positions-row name feeds the close."""
    assert cbp.effective_symbol(None, {"symbol": "XAUUSD"}) == "XAUUSD"


def test_effective_symbol_skips_relay_artifacts() -> None:
    """Relay artifacts (SYMBOL_<symbolId>) are NOT real names — skipped so
    the broker-side reconcile fallback engages instead of closing on a
    bogus symbol."""
    assert cbp.effective_symbol(None, {"symbol": "SYMBOL_9"}) is None
    assert cbp.effective_symbol(None, {"symbol": "SYMBOL_12345"}) is None
    assert cbp.effective_symbol(None, {"symbol": "symbol_9"}) is None
    # --symbol explicitly given beats the artifact skip (caller knew best).
    assert cbp.effective_symbol("EURUSD", {"symbol": "SYMBOL_9"}) == "EURUSD"


def test_effective_symbol_absent_or_junk_rows() -> None:
    assert cbp.effective_symbol(None, {}) is None
    assert cbp.effective_symbol(None, {"symbol": ""}) is None
    assert cbp.effective_symbol(None, {"symbol": None}) is None
    assert cbp.effective_symbol(None, None) is None
    assert cbp.effective_symbol(None, "junk") is None


# ── Ack classification ────────────────────────────────────────────────────


def test_classify_ack_accepted_proceeds_to_poll() -> None:
    ack = {"order_id": "close-777", "status": "filled", "accepted": True}
    assert cbp.classify_ack(ack) is None
    ack_indeterminate = {
        "order_id": "close-777", "status": "submitted",
        "accepted": True, "reason": "indeterminate_no_execution_event",
    }
    assert cbp.classify_ack(ack_indeterminate) is None


@pytest.mark.parametrize(
    "ack",
    [
        {"order_id": "close-777", "status": "rejected", "accepted": False,
         "reason": "POSITION_NOT_FOUND: gone"},
        {"order_id": "close-777", "status": "submit_failed", "accepted": False},
        {"order_id": "close-777", "status": "submitted"},  # NO accepted key
        {"order_id": "close-777", "accepted": False},
        "not-a-dict",
        None,
    ],
)
def test_classify_ack_failures_exit_5(ack) -> None:
    assert cbp.classify_ack(ack) == cbp.EXIT_CLOSE_FAILED


# ── main() end-to-end with fake clients ───────────────────────────────────

_POS = {"position_id": "777", "symbol": "XAUUSD", "side": "BUY",
        "volume_lots": "0.01", "entry_price": "2633.1", "sl": None,
        "tp": None, "unrealized_pnl": "1.23", "open_time": None}


def _argv(wait: float = 0.3) -> list[str]:
    return ["--position-id", "777", "--volume-lots", "0.01",
            "--socket", "/tmp/fake-broker.sock", "--wait-seconds", str(wait)]


def test_main_ok_when_position_disappears(monkeypatch) -> None:
    calls = {"n": 0}

    def fake_positions(socket_path: str) -> dict:
        calls["n"] += 1
        if calls["n"] == 1:  # pre-close query: position present
            return {"count": 1, "positions": [dict(_POS)]}
        return {"count": 0, "positions": []}  # post-close: gone

    sent: list[dict] = []

    def fake_send(socket_path: str, position_id: int, volume_lots: float,
                  symbol: str | None = None) -> dict:
        sent.append({"position_id": position_id, "volume_lots": volume_lots,
                     "symbol": symbol})
        return {"order_id": f"close-{position_id}", "status": "filled",
                "accepted": True}

    monkeypatch.setattr(cbp, "_query_positions", fake_positions)
    monkeypatch.setattr(cbp, "_send_close", fake_send)
    assert cbp.main(_argv()) == cbp.EXIT_OK
    # r3: the row's real symbol (XAUUSD) auto-feeds the close.
    assert sent == [{"position_id": 777, "volume_lots": 0.01,
                     "symbol": "XAUUSD"}]
    assert calls["n"] >= 2  # pre-close + at least one poll


def test_main_position_not_found(monkeypatch) -> None:
    monkeypatch.setattr(
        cbp, "_query_positions",
        lambda socket_path: {"count": 0, "positions": []},
    )
    sent: list = []
    monkeypatch.setattr(
        cbp, "_send_close",
        lambda socket_path, pid, vol, symbol=None: sent.append((pid, vol)),
    )
    assert cbp.main(_argv()) == cbp.EXIT_POSITION_NOT_FOUND
    assert sent == [], "close must NOT be sent for an unknown position"


def test_main_volume_mismatch_warns_but_proceeds(
    monkeypatch, caplog
) -> None:
    row = dict(_POS)
    row["volume_lots"] = "0.10"  # live 0.10 vs requested 0.01

    def fake_positions(socket_path: str) -> dict:
        if fake_positions.first:
            fake_positions.first = False
            return {"count": 1, "positions": [row]}
        return {"count": 0, "positions": []}

    fake_positions.first = True
    monkeypatch.setattr(cbp, "_query_positions", fake_positions)
    monkeypatch.setattr(
        cbp, "_send_close",
        lambda socket_path, pid, vol, symbol=None: {
            "order_id": f"close-{pid}", "status": "filled", "accepted": True},
    )
    assert cbp.main(_argv()) == cbp.EXIT_OK  # warn, not abort
    import logging
    assert any(
        "VOLUME MISMATCH" in r.message
        for r in caplog.records if r.levelno == logging.WARNING
    )


def test_main_rejected_ack_exits_5(monkeypatch) -> None:
    monkeypatch.setattr(
        cbp, "_query_positions",
        lambda socket_path: {"count": 1, "positions": [dict(_POS)]},
    )
    monkeypatch.setattr(
        cbp, "_send_close",
        lambda socket_path, pid, vol, symbol=None: {
            "order_id": f"close-{pid}", "status": "rejected",
            "accepted": False, "reason": "TRADING_BAD_VOLUME: min volume"},
    )
    assert cbp.main(_argv()) == cbp.EXIT_CLOSE_FAILED


def test_main_still_present_after_wait_exits_6(monkeypatch) -> None:
    monkeypatch.setattr(
        cbp, "_query_positions",
        lambda socket_path: {"count": 1, "positions": [dict(_POS)]},
    )
    monkeypatch.setattr(
        cbp, "_send_close",
        lambda socket_path, pid, vol, symbol=None: {
            "order_id": f"close-{pid}", "status": "submitted",
            "accepted": True, "reason": "indeterminate_no_execution_event"},
    )
    assert cbp.main(_argv(wait=0.2)) == cbp.EXIT_STILL_PRESENT


def test_main_broker_unavailable_exits_3(monkeypatch) -> None:
    def unavailable(socket_path: str) -> dict:
        raise BrokerUnavailableError("broker socket absent")

    monkeypatch.setattr(cbp, "_query_positions", unavailable)
    assert cbp.main(_argv()) == cbp.EXIT_BROKER_UNAVAILABLE


def test_main_e_not_connected_exits_3(monkeypatch) -> None:
    def not_connected(socket_path: str) -> dict:
        raise BrokerProtocolError(
            "session not operational", error_code="E_NOT_CONNECTED",
        )

    monkeypatch.setattr(cbp, "_query_positions", not_connected)
    assert cbp.main(_argv()) == cbp.EXIT_BROKER_UNAVAILABLE


def test_main_send_phase_broker_down_exits_3(monkeypatch) -> None:
    monkeypatch.setattr(
        cbp, "_query_positions",
        lambda socket_path: {"count": 1, "positions": [dict(_POS)]},
    )

    def dead_send(socket_path: str, pid: int, vol: float,
                  symbol: str | None = None) -> dict:
        raise BrokerUnavailableError("connection lost while sending")

    monkeypatch.setattr(cbp, "_send_close", dead_send)
    assert cbp.main(_argv()) == cbp.EXIT_BROKER_UNAVAILABLE


def test_main_bad_cli_shape_short_circuits(monkeypatch) -> None:
    """Bad --volume-lots exits 2 BEFORE any socket contact (fakes would
    explode if called)."""
    def explode(socket_path: str) -> dict:
        raise AssertionError("must not touch the broker with bad args")

    monkeypatch.setattr(cbp, "_query_positions", explode)
    argv = ["--position-id", "777", "--volume-lots", "0",
            "--socket", "/tmp/fake-broker.sock"]
    assert cbp.main(argv) == cbp.EXIT_BAD_ARGS


def test_main_cli_symbol_passes_through(monkeypatch) -> None:
    """r3: --symbol rides into the send-order params verbatim (normalized)."""
    captured: list[dict] = []

    def fake_send(socket_path: str, pid: int, vol: float,
                  symbol: str | None = None) -> dict:
        captured.append({"symbol": symbol})
        return {"order_id": f"close-{pid}", "status": "filled",
                "accepted": True}

    state = {"queries": 0}

    def fake_positions(socket_path: str) -> dict:
        state["queries"] += 1
        if state["queries"] == 1:  # pre-close: position present (artifact row)
            return {"count": 1, "positions": [dict(_POS, symbol="SYMBOL_9")]}
        return {"count": 0, "positions": []}  # post-close: gone

    monkeypatch.setattr(cbp, "_query_positions", fake_positions)
    monkeypatch.setattr(cbp, "_send_close", fake_send)
    argv = _argv() + ["--symbol", "xauusd"]
    assert cbp.main(argv) == cbp.EXIT_OK
    assert captured == [{"symbol": "XAUUSD"}]


def test_main_relay_artifact_row_skips_symbol(monkeypatch, caplog) -> None:
    """r3: a SYMBOL_<id> relay-artifact row is NOT forwarded — the close
    goes out without a symbol so the broker-side reconcile fallback
    engages; the decision is logged."""
    import logging

    captured: list[dict] = []

    def fake_send(socket_path: str, pid: int, vol: float,
                  symbol: str | None = None) -> dict:
        captured.append({"symbol": symbol})
        return {"order_id": f"close-{pid}", "status": "filled",
                "accepted": True}

    state = {"queries": 0}

    def fake_positions(socket_path: str) -> dict:
        state["queries"] += 1
        if state["queries"] == 1:
            return {"count": 1, "positions": [dict(_POS, symbol="SYMBOL_9")]}
        return {"count": 0, "positions": []}

    monkeypatch.setattr(cbp, "_query_positions", fake_positions)
    monkeypatch.setattr(cbp, "_send_close", fake_send)
    with caplog.at_level(logging.INFO):
        assert cbp.main(_argv()) == cbp.EXIT_OK
    assert captured == [{"symbol": None}], "artifact symbol must not forward"
    assert any("reconcile fallback" in r.message
               for r in caplog.records)


# ── RULE #1 source guard ──────────────────────────────────────────────────


def test_no_direct_connect_imports() -> None:
    """The script must ride the broker IPC client only — no adapter
    direct-connect session/feed/API client imports anywhere in it."""
    import inspect

    src = inspect.getsource(cbp)
    for forbidden in (
        "OpenApiSpotFeed", "open_api_spot_feed",
        "cTraderAPIClient", "ctrader_api_client",
        "fix_session", "FIXSession",
    ):
        assert forbidden not in src, f"forbidden direct-connect name: {forbidden}"
    assert "from ctrader_broker import BrokerClient" in src
    assert "from ctrader_broker import BrokerFeedClient" in src
