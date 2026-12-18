#!/usr/bin/env python3
"""Tests for live.executor using mocked AlpacaClient."""

from unittest.mock import MagicMock, patch

import pytest
import requests

from live.config import LiveConfig
from live.executor import (
    KillSwitchError,
    StrategyMismatchError,
    _is_market_hours_et,
    _send_kill_switch_alert,
    execute_poll_phase,
    execute_signals,
)
from live.state_db import StateDB


@pytest.fixture
def config() -> LiveConfig:
    """Default config with entry_tif='day'."""
    return LiveConfig(entry_tif="day")


@pytest.fixture
def opg_config() -> LiveConfig:
    """OPG config for OPG-specific tests."""
    return LiveConfig(entry_tif="opg")


@pytest.fixture
def db() -> StateDB:
    return StateDB(":memory:")


@pytest.fixture
def mock_alpaca() -> MagicMock:
    client = MagicMock(
        spec_set=[
            "latest_ask",
            "cancel_order",
            "place_order",
            "get_order",
            "get_order_by_client_id",
            "get_positions",
            "get_account",
            "get_clock",
        ]
    )
    client.get_order_by_client_id.return_value = None
    client.latest_ask.return_value = 100.0
    client.get_positions.return_value = []
    client.get_account.return_value = {"buying_power": "100000"}
    client.get_clock.return_value = {"is_open": False}
    return client


TRADE_DATE = "2026-02-17"
RUN_ID = "exec-2026-02-17-test"


def _make_http_error(status_code: int, body: dict) -> requests.HTTPError:
    """Create a requests.HTTPError with a mock response."""
    response = MagicMock()
    response.status_code = status_code
    response.json.return_value = body
    error = requests.HTTPError(response=response)
    return error


def _make_signals(exits=None, entries=None):
    return {
        "trade_date": TRADE_DATE,
        "strategy": "nwl_p4",
        "signal_role": "execution",
        "exits": exits or [],
        "entries": entries or [],
    }


class TestKillSwitch:
    def test_kill_switch_blocks(self, config, db, mock_alpaca):
        """Kill switch on => KillSwitchError."""
        db.set_kill_switch(True)
        with pytest.raises(KillSwitchError):
            execute_signals(
                config,
                db,
                mock_alpaca,
                _make_signals(),
                TRADE_DATE,
                RUN_ID,
            )


class TestStrategyGuard:
    def test_rejects_shadow_signal_even_with_same_strategy(self, config, db, mock_alpaca):
        signals = {
            "trade_date": TRADE_DATE,
            "strategy": "nwl_p4",
            "signal_role": "shadow",
            "exits": [],
            "entries": [],
        }

        with pytest.raises(StrategyMismatchError):
            execute_signals(config, db, mock_alpaca, signals, TRADE_DATE, RUN_ID)

    def test_rejects_legacy_ema_strategy(self, config, db, mock_alpaca):
        signals = {
            "trade_date": TRADE_DATE,
            "strategy": "ema_p10",
            "signal_role": "execution",
            "exits": [],
            "entries": [],
        }

        with pytest.raises(StrategyMismatchError):
            execute_signals(config, db, mock_alpaca, signals, TRADE_DATE, RUN_ID)


class TestPhaseA:
    def test_cancel_stop_before_sell(self, config, db, mock_alpaca):
        """Stop order is canceled before placing market sell."""
        mock_alpaca.place_order.return_value = {"id": "sell-001"}
        pid = db.add_position(
            "AAPL",
            "2026-02-10",
            150,
            10,
            10,
            1500,
            135,
            "stop-old-001",
            None,
            None,
            None,
            None,
            None,
            None,
        )
        mock_alpaca.get_positions.return_value = [{"symbol": "AAPL", "qty": "10"}]
        mock_alpaca.get_order.side_effect = [fill("canceled", 0), fill()]

        signals = _make_signals(
            exits=[
                {
                    "ticker": "AAPL",
                    "position_id": pid,
                    "qty": 10,
                    "stop_order_id": "stop-old-001",
                }
            ]
        )

        with patch("live.executor.POLL_INTERVAL", 0):
            counts = execute_signals(
                config,
                db,
                mock_alpaca,
                signals,
                TRADE_DATE,
                RUN_ID,
                skip_time_check=True,
            )

        mock_alpaca.cancel_order.assert_called_once_with("stop-old-001")
        mock_alpaca.place_order.assert_called_once()
        assert counts["exits_executed"] == 1

    def test_stop_already_filled(self, config, db, mock_alpaca):
        """If stop was already filled (422), fetch fill price from Alpaca and close position."""
        mock_alpaca.cancel_order.side_effect = _make_http_error(
            422, {"code": 42210000, "message": "order is not cancelable"}
        )
        mock_alpaca.get_order.return_value = {
            "status": "filled",
            "filled_avg_price": "135.00",
            "filled_qty": "10",
        }

        # Signal matches production format: no stop_price/pnl/return_pct
        signals = _make_signals(
            exits=[
                {
                    "ticker": "AAPL",
                    "position_id": 1,
                    "qty": 10,
                    "entry_price": 150.0,
                    "stop_order_id": "stop-filled-001",
                }
            ]
        )

        pid = db.add_position(
            ticker="AAPL",
            entry_date="2026-02-10",
            entry_price=150.0,
            target_shares=10,
            actual_shares=10,
            invested=1500.0,
            stop_price=135.0,
            stop_order_id="stop-filled-001",
            score=None,
            grade=None,
            grade_source=None,
            report_date=None,
            company_name=None,
            gap_size=None,
        )

        signals["exits"][0]["position_id"] = pid

        counts = execute_signals(
            config,
            db,
            mock_alpaca,
            signals,
            TRADE_DATE,
            RUN_ID,
            skip_time_check=True,
        )

        # No market sell should be placed
        mock_alpaca.place_order.assert_not_called()
        # Fill price fetched from Alpaca
        mock_alpaca.get_order.assert_called_with("stop-filled-001")
        assert counts["exits_executed"] == 1
        # Position should be closed with correct exit price and PnL
        open_pos = db.get_open_positions()
        assert len(open_pos) == 0

    def test_stop_filled_get_order_fails(self, config, db, mock_alpaca):
        """If stop filled but cannot fetch fill price, leave position open."""
        mock_alpaca.cancel_order.side_effect = _make_http_error(
            422, {"code": 42210000, "message": "order is not cancelable"}
        )
        mock_alpaca.get_order.side_effect = Exception("API timeout")

        signals = _make_signals(
            exits=[
                {
                    "ticker": "AAPL",
                    "position_id": 1,
                    "qty": 10,
                    "entry_price": 150.0,
                    "stop_order_id": "stop-filled-001",
                }
            ]
        )

        pid = db.add_position(
            ticker="AAPL",
            entry_date="2026-02-10",
            entry_price=150.0,
            target_shares=10,
            actual_shares=10,
            invested=1500.0,
            stop_price=135.0,
            stop_order_id="stop-filled-001",
            score=None,
            grade=None,
            grade_source=None,
            report_date=None,
            company_name=None,
            gap_size=None,
        )
        signals["exits"][0]["position_id"] = pid

        counts = execute_signals(
            config,
            db,
            mock_alpaca,
            signals,
            TRADE_DATE,
            RUN_ID,
            skip_time_check=True,
        )

        # Position left open for reconciliation
        open_pos = db.get_open_positions()
        assert len(open_pos) == 1
        assert counts["stop_filled_unresolved"] == 1

    def test_stop_cancel_422_unknown_message(self, config, db, mock_alpaca):
        """422 with unknown message should not be treated as stop filled."""
        mock_alpaca.cancel_order.side_effect = _make_http_error(
            422, {"code": 99999999, "message": "unknown error"}
        )

        signals = _make_signals(
            exits=[
                {
                    "ticker": "AAPL",
                    "position_id": 1,
                    "qty": 10,
                    "entry_price": 150.0,
                    "stop_order_id": "stop-err-001",
                }
            ]
        )
        pid = db.add_position(
            ticker="AAPL",
            entry_date="2026-02-10",
            entry_price=150.0,
            target_shares=10,
            actual_shares=10,
            invested=1500.0,
            stop_price=135.0,
            stop_order_id="stop-err-001",
            score=None,
            grade=None,
            grade_source=None,
            report_date=None,
            company_name=None,
            gap_size=None,
        )
        signals["exits"][0]["position_id"] = pid

        execute_signals(
            config,
            db,
            mock_alpaca,
            signals,
            TRADE_DATE,
            RUN_ID,
            skip_time_check=True,
        )

        # Unconfirmed cancellation must not cause a second sell.
        mock_alpaca.place_order.assert_not_called()
        assert db.is_kill_switch_on()

    def test_stop_cancel_500_not_treated_as_filled(self, config, db, mock_alpaca, caplog):
        """HTTP 500 should not be treated as stop filled."""
        response = requests.Response()
        response.status_code = 500
        mock_alpaca.cancel_order.side_effect = requests.HTTPError(response=response)

        signals = _make_signals(
            exits=[
                {
                    "ticker": "AAPL",
                    "position_id": 1,
                    "qty": 10,
                    "entry_price": 150.0,
                    "stop_order_id": "stop-500-001",
                }
            ]
        )
        pid = db.add_position(
            ticker="AAPL",
            entry_date="2026-02-10",
            entry_price=150.0,
            target_shares=10,
            actual_shares=10,
            invested=1500.0,
            stop_price=135.0,
            stop_order_id="stop-500-001",
            score=None,
            grade=None,
            grade_source=None,
            report_date=None,
            company_name=None,
            gap_size=None,
        )
        signals["exits"][0]["position_id"] = pid

        execute_signals(
            config,
            db,
            mock_alpaca,
            signals,
            TRADE_DATE,
            RUN_ID,
            skip_time_check=True,
        )

        assert "HTTP 500" in caplog.text
        # Unconfirmed cancellation must not cause a second sell.
        mock_alpaca.place_order.assert_not_called()
        assert db.is_kill_switch_on()


@pytest.fixture
def exit_signal(db, mock_alpaca):
    pid = db.add_position(
        "ABC", "2026-02-10", 100, 10, 10, 1000, 90, "old", None, None, None, None, None, None
    )
    mock_alpaca.get_positions.return_value = [{"symbol": "ABC", "qty": "10"}]
    mock_alpaca.place_order.return_value = {"id": "exit-1"}
    return _make_signals(
        exits=[
            {
                "ticker": "ABC",
                "qty": 10,
                "entry_price": 100,
                "position_id": pid,
                "stop_order_id": "old",
            }
        ],
        entries=[{"ticker": "XYZ", "qty": 10, "report_price": 100, "stop_price": 90}],
    )


@pytest.mark.parametrize(
    "prior",
    [
        {"status": "canceled", "filled_qty": "3"},
        {"status": "pending_cancel", "filled_qty": "0"},
        {"status": "canceled"},
        {"status": "expired", "filled_qty": 0.5},
        {"status": "canceled", "filled_qty": "0", "symbol": "OTHER"},
        TimeoutError(),
    ],
)
def test_successful_cancel_still_requires_zero_fill(
    config, db, mock_alpaca, alert, exit_signal, prior
):
    mock_alpaca.get_order.side_effect = [prior]
    with patch("live.executor.time.sleep"):
        execute_signals(
            config, db, mock_alpaca, exit_signal, TRADE_DATE, RUN_ID, skip_time_check=True
        )
    mock_alpaca.get_order.assert_called_once_with("old")
    mock_alpaca.place_order.assert_not_called()
    assert db.is_kill_switch_on()
    assert db.get_open_positions()[0]["stop_order_id"] == "old"
    alert.assert_called_once()


@pytest.mark.parametrize(
    "positions",
    [
        [],
        [{"symbol": "ABC", "qty": "7"}],
        [{"symbol": "ABC", "qty": "10.5"}],
        [{"symbol": "ABC", "qty": "10", "side": "short"}],
    ],
)
def test_zero_stop_fill_requires_matching_broker_shares(
    config, db, mock_alpaca, alert, exit_signal, positions
):
    mock_alpaca.get_positions.return_value = positions
    mock_alpaca.get_order.return_value = fill("canceled", 0)
    with patch("live.executor.time.sleep"):
        execute_signals(
            config, db, mock_alpaca, exit_signal, TRADE_DATE, RUN_ID, skip_time_check=True
        )
    mock_alpaca.place_order.assert_not_called()
    assert db.is_kill_switch_on()
    alert.assert_called_once()


def test_successful_cancel_can_race_full_stop_fill(config, db, mock_alpaca, exit_signal):
    mock_alpaca.get_order.return_value = fill()
    exit_signal["entries"] = []
    with patch("live.executor.time.sleep"):
        execute_signals(config, db, mock_alpaca, exit_signal, TRADE_DATE, RUN_ID)
    mock_alpaca.place_order.assert_not_called()
    assert not db.get_open_positions()
    assert not db.is_kill_switch_on()


@pytest.mark.parametrize(("status", "shares"), [("new", 0), ("partially_filled", 3)])
def test_exit_timeout_halts_then_recovers_without_resubmission(
    config, db, mock_alpaca, alert, exit_signal, status, shares
):
    mock_alpaca.get_order.side_effect = lambda oid: (
        fill("canceled", 0) if oid == "old" else fill(status, shares)
    )
    with patch("live.executor.time.sleep"):
        counts = execute_signals(
            config, db, mock_alpaca, exit_signal, TRADE_DATE, RUN_ID, skip_time_check=True
        )
    assert db.is_kill_switch_on()
    assert counts["entries_executed"] == 0
    alert.assert_called_once()
    mock_alpaca.place_order.assert_called_once()
    assert db.get_pending_orders(TRADE_DATE, "exit")
    assert db.get_open_positions()[0]["stop_order_id"] is None
    mock_alpaca.get_order.side_effect = None
    mock_alpaca.get_order.return_value = fill()
    with patch("live.executor.time.sleep"):
        execute_poll_phase(config, db, mock_alpaca, "2026-02-18", "next-day")
        execute_poll_phase(config, db, mock_alpaca, "2026-02-18", "repeat")
    assert not db.get_open_positions()
    assert not db.get_pending_orders(TRADE_DATE, "exit")
    assert db.is_kill_switch_on()
    mock_alpaca.place_order.assert_called_once()


@pytest.mark.parametrize("status", ["canceled", "filled"])
def test_partial_exit_never_closes_whole_position(
    config, db, mock_alpaca, alert, exit_signal, status
):
    mock_alpaca.get_order.side_effect = [fill("canceled", 0), fill(status, 3)]
    with patch("live.executor.time.sleep"):
        execute_signals(
            config, db, mock_alpaca, exit_signal, TRADE_DATE, RUN_ID, skip_time_check=True
        )
    assert db.is_kill_switch_on()
    assert len(db.get_open_positions()) == 1
    mock_alpaca.place_order.assert_called_once()
    alert.assert_called_once()


def test_prior_exit_resolves_before_stale_next_day_signal(config, db, mock_alpaca, exit_signal):
    exit_row = exit_signal["exits"][0]
    exit_signal["entries"] = []
    exit_row["stop_order_id"] = None
    db.update_stop_order_id(exit_row["position_id"], None)
    db.add_order(
        f"{TRADE_DATE}_ABC_exit_sell",
        "ABC",
        "sell",
        "exit",
        TRADE_DATE,
        10,
        alpaca_order_id="earlier",
        exit_position_id=exit_row["position_id"],
    )
    mock_alpaca.get_order.return_value = fill()
    mock_alpaca.get_positions.return_value = []
    with patch("live.executor.time.sleep"):
        execute_signals(config, db, mock_alpaca, exit_signal, "2026-02-18", RUN_ID)
    mock_alpaca.place_order.assert_not_called()
    assert not db.get_open_positions()


def test_missing_stop_does_not_bypass_broker_share_check(config, db, mock_alpaca, exit_signal):
    row = exit_signal["exits"][0]
    row["stop_order_id"] = None
    db.update_stop_order_id(row["position_id"], None)
    mock_alpaca.get_positions.return_value = [{"symbol": "ABC", "qty": "7"}]
    with patch("live.executor.time.sleep"):
        execute_signals(config, db, mock_alpaca, exit_signal, TRADE_DATE, RUN_ID)
    mock_alpaca.place_order.assert_not_called()
    assert db.is_kill_switch_on()


def test_lost_market_sell_response_reconciled_next_poll(config, db, mock_alpaca, exit_signal):
    mock_alpaca.get_order.return_value = fill("canceled", 0)
    mock_alpaca.place_order.side_effect = TimeoutError("lost response")
    execute_signals(config, db, mock_alpaca, exit_signal, TRADE_DATE, RUN_ID)
    assert db.is_kill_switch_on()
    assert db.get_pending_orders(TRADE_DATE, "exit")
    mock_alpaca.get_order_by_client_id.return_value = dict(
        fill(),
        id="restored",
        symbol="ABC",
        side="sell",
        client_order_id=f"{TRADE_DATE}_ABC_exit_sell",
    )
    execute_poll_phase(config, db, mock_alpaca, TRADE_DATE, "recovered")
    assert not db.get_open_positions()
    assert not db.get_pending_orders(TRADE_DATE, "exit")
    mock_alpaca.place_order.assert_called_once()


def test_exit_poll_does_not_close_replacement_position(config, db, mock_alpaca, exit_signal, alert):
    pid = exit_signal["exits"][0]["position_id"]
    db.add_order(
        f"{TRADE_DATE}_ABC_exit_sell",
        "ABC",
        "sell",
        "exit",
        TRADE_DATE,
        10,
        alpaca_order_id="old-exit",
        exit_position_id=pid,
    )
    db.close_position(pid, TRADE_DATE, 100.0, "manual", 0, 0)
    new_pid = db.add_position(
        "ABC", TRADE_DATE, 120, 10, 10, 1200, 108, "new-stop", None, None, None, None, None, None
    )
    mock_alpaca.get_order.return_value = fill()
    execute_poll_phase(config, db, mock_alpaca, TRADE_DATE, "poll-again")
    assert db.get_open_positions()[0]["position_id"] == new_pid
    assert db.is_kill_switch_on()
    alert.assert_called_once()


class TestIdempotency:
    def test_idempotent_order(self, config, db, mock_alpaca):
        """Same client_order_id in DB means skip (no duplicate)."""
        # Pre-insert order in DB
        db.add_order(
            client_order_id=f"{TRADE_DATE}_AAPL_exit_sell",
            ticker="AAPL",
            side="sell",
            intent="exit",
            trade_date=TRADE_DATE,
            qty=10,
        )

        signals = _make_signals(
            exits=[
                {
                    "ticker": "AAPL",
                    "position_id": None,
                    "qty": 10,
                    "stop_order_id": None,
                }
            ]
        )

        counts = execute_signals(
            config,
            db,
            mock_alpaca,
            signals,
            TRADE_DATE,
            RUN_ID,
            skip_time_check=True,
        )

        mock_alpaca.place_order.assert_not_called()
        # An unverified pending exit cannot release a position slot.
        assert counts["exits_executed"] == 0
        assert db.is_kill_switch_on()


class TestPhaseC:
    def test_recount_positions(self, config, db, mock_alpaca):
        """After sells, available slots reflect real Alpaca positions."""
        # Alpaca reports 18 positions after sells
        mock_alpaca.get_positions.return_value = [{"symbol": f"S{i}"} for i in range(18)]
        mock_alpaca.place_order.side_effect = [{"id": f"order-{i}"} for i in range(4)]
        mock_alpaca.get_order.return_value = {
            "status": "filled",
            "filled_avg_price": "100.0",
            "filled_qty": "10",
            "qty": "10",
        }

        signals = _make_signals(
            entries=[
                {"ticker": "NEW1", "qty": 10, "report_price": 100.0, "stop_price": 90.0},
                {"ticker": "NEW2", "qty": 10, "report_price": 100.0, "stop_price": 90.0},
                {"ticker": "NEW3", "qty": 10, "report_price": 100.0, "stop_price": 90.0},
            ]
        )

        with patch("live.executor.POLL_INTERVAL", 0):
            counts = execute_signals(
                config,
                db,
                mock_alpaca,
                signals,
                TRADE_DATE,
                RUN_ID,
                skip_time_check=True,
            )

        # max_positions=20, open=18, so only 2 entries can go through
        assert counts["entries_executed"] == 2
        assert counts["skipped"] == 1


class TestDayEntry:
    def test_day_entry_and_gtc_stop(self, config, db, mock_alpaca):
        mock_alpaca.place_order.side_effect = [
            # First call: buy order
            {"id": "buy-fallback-001"},
            # Second call: stop order (after fill)
            {"id": "stop-fallback-001"},
        ]
        mock_alpaca.get_order.return_value = {
            "status": "filled",
            "filled_avg_price": "100.0",
            "filled_qty": "10",
            "qty": "10",
        }

        signals = _make_signals(
            entries=[
                {"ticker": "AAPL", "qty": 10, "report_price": 100.0, "stop_price": 90.0},
            ]
        )

        with patch("live.executor.POLL_INTERVAL", 0):
            counts = execute_signals(
                config,
                db,
                mock_alpaca,
                signals,
                TRADE_DATE,
                RUN_ID,
                skip_time_check=True,
            )

        assert counts["entries_executed"] == 1
        # place_order called twice: buy + stop
        assert mock_alpaca.place_order.call_count == 2
        # Verify the stop order params
        stop_call = mock_alpaca.place_order.call_args_list[1]
        assert stop_call.kwargs["type"] == "stop"
        assert stop_call.kwargs["time_in_force"] == "gtc"
        assert stop_call.kwargs["stop_price"] == 90.0


class TestKillSwitchOnStopFailure:
    def test_kill_switch_on_stop_failure(self, config, db, mock_alpaca):
        """Kill switch activates when stop placement fails after buy fill."""
        mock_alpaca.place_order.side_effect = [
            # Buy order succeeds
            {"id": "buy-001"},
            # Stop order fails
            Exception("network error"),
        ]
        mock_alpaca.get_order.return_value = {
            "status": "filled",
            "filled_avg_price": "100.0",
            "filled_qty": "10",
            "qty": "10",
        }

        signals = _make_signals(
            entries=[
                {"ticker": "AAPL", "qty": 10, "report_price": 100.0, "stop_price": 90.0},
            ]
        )

        with patch("live.executor.POLL_INTERVAL", 0):
            execute_signals(
                config,
                db,
                mock_alpaca,
                signals,
                TRADE_DATE,
                RUN_ID,
                skip_time_check=True,
            )

        assert db.is_kill_switch_on() is True


class TestEntryTimeGuard:
    def test_entry_time_guard(self, config, db, mock_alpaca):
        """Entry blocked after cutoff minutes past open."""
        mock_alpaca.get_clock.return_value = {"is_open": True}

        signals = _make_signals(
            entries=[
                {"ticker": "AAPL", "qty": 10, "report_price": 100.0, "stop_price": 90.0},
            ]
        )

        # Mock datetime.now(ET) to be 30 min after open
        fake_now = MagicMock()
        fake_now.replace.return_value = MagicMock()
        # 30 min after open = 1800 seconds
        fake_now.__sub__ = MagicMock(return_value=MagicMock())
        fake_now.__sub__.return_value.total_seconds.return_value = 1800.0

        with patch("live.executor.datetime") as mock_dt:
            mock_dt.now.return_value = fake_now
            mock_dt.fromisoformat = MagicMock()
            counts = execute_signals(
                config,
                db,
                mock_alpaca,
                signals,
                TRADE_DATE,
                RUN_ID,
                skip_time_check=False,
            )

        assert counts["skipped"] == 1
        assert counts["entries_executed"] == 0

    def test_entry_time_guard_skip(self, config, db, mock_alpaca):
        """--skip-time-check bypasses time guard."""
        mock_alpaca.place_order.side_effect = [{"id": f"order-{i}"} for i in range(4)]
        mock_alpaca.get_order.return_value = {
            "status": "filled",
            "filled_avg_price": "100.0",
            "filled_qty": "10",
            "qty": "10",
        }

        signals = _make_signals(
            entries=[
                {"ticker": "AAPL", "qty": 10, "report_price": 100.0, "stop_price": 90.0},
            ]
        )

        with patch("live.executor.POLL_INTERVAL", 0):
            counts = execute_signals(
                config,
                db,
                mock_alpaca,
                signals,
                TRADE_DATE,
                RUN_ID,
                skip_time_check=True,
            )

        assert counts["entries_executed"] == 1
        # get_clock should not be called when skip_time_check=True
        mock_alpaca.get_clock.assert_not_called()


class TestDailyOrderLimit:
    def test_daily_order_limit(self, config, db, mock_alpaca):
        """Orders stop at daily limit."""
        # Fill up daily trade orders (entry+exit)
        for i in range(config.max_daily_trade_orders):
            db.add_order(
                client_order_id=f"fill-{i}",
                ticker=f"S{i}",
                side="buy",
                intent="entry",
                trade_date=TRADE_DATE,
                qty=10,
            )

        signals = _make_signals(
            entries=[
                {"ticker": "NEWSTOCK", "qty": 10, "report_price": 100.0, "stop_price": 90.0},
            ]
        )

        counts = execute_signals(
            config,
            db,
            mock_alpaca,
            signals,
            TRADE_DATE,
            RUN_ID,
            skip_time_check=True,
        )

        assert counts["skipped"] == 1
        assert counts["entries_executed"] == 0
        mock_alpaca.place_order.assert_not_called()


class TestBuyingPowerCheck:
    def test_buying_power_check(self, config, db, mock_alpaca):
        """Entries stop when buying power is below minimum."""
        mock_alpaca.get_account.return_value = {"buying_power": "1000"}

        signals = _make_signals(
            entries=[
                {"ticker": "AAPL", "qty": 10, "report_price": 100.0, "stop_price": 90.0},
            ]
        )

        counts = execute_signals(
            config,
            db,
            mock_alpaca,
            signals,
            TRADE_DATE,
            RUN_ID,
            skip_time_check=True,
        )

        assert counts["skipped"] == 1
        assert counts["entries_executed"] == 0


class TestDryRun:
    def test_dry_run(self, config, db, mock_alpaca):
        """No actual API calls in dry run mode."""
        signals = _make_signals(
            exits=[
                {
                    "ticker": "AAPL",
                    "position_id": None,
                    "qty": 10,
                    "stop_order_id": "stop-001",
                }
            ],
            entries=[
                {"ticker": "MSFT", "qty": 10, "report_price": 100.0, "stop_price": 90.0},
            ],
        )

        counts = execute_signals(
            config,
            db,
            mock_alpaca,
            signals,
            TRADE_DATE,
            RUN_ID,
            dry_run=True,
            skip_time_check=True,
        )

        assert counts["exits_executed"] == 1
        assert counts["entries_executed"] == 1
        mock_alpaca.place_order.assert_not_called()
        mock_alpaca.cancel_order.assert_not_called()
        mock_alpaca.get_order.assert_not_called()


# ── OPG-specific tests ──────────────────────────────────────────────────


class TestOPGSkipsBracket:
    def test_opg_skips_bracket(self, opg_config, db, mock_alpaca):
        """OPG mode places plain buy with tif=opg, no bracket."""
        mock_alpaca.place_order.return_value = {"id": "opg-buy-001"}

        signals = _make_signals(
            entries=[
                {"ticker": "AAPL", "qty": 10, "report_price": 100.0, "stop_price": 90.0},
            ]
        )

        counts = execute_signals(
            opg_config,
            db,
            mock_alpaca,
            signals,
            TRADE_DATE,
            RUN_ID,
            skip_time_check=True,
            skip_poll=True,
        )

        assert counts["entries_executed"] == 1
        # place_order should be called with tif="opg"
        mock_alpaca.place_order.assert_called_once()
        call_kwargs = mock_alpaca.place_order.call_args.kwargs
        assert call_kwargs["time_in_force"] == "opg"
        assert call_kwargs["type"] == "market"

        # Verify planned_stop_price was stored in DB
        order = db.get_order_by_client_id(f"{TRADE_DATE}_AAPL_entry_buy")
        assert order is not None
        assert order["planned_stop_price"] == 90.0


class TestOPGBlockedDuringMarketHours:
    def test_opg_blocked_during_market_hours(self, opg_config, db, mock_alpaca):
        """OPG entry blocked when market is open (9:28-19:00 ET)."""
        # Mock _is_market_hours_et to return True
        signals = _make_signals(
            entries=[
                {"ticker": "AAPL", "qty": 10, "report_price": 100.0, "stop_price": 90.0},
            ]
        )

        with patch("live.executor._is_market_hours_et", return_value=True):
            counts = execute_signals(
                opg_config,
                db,
                mock_alpaca,
                signals,
                TRADE_DATE,
                RUN_ID,
                skip_time_check=False,
            )

        assert counts["skipped"] == 1
        assert counts["entries_executed"] == 0
        mock_alpaca.place_order.assert_not_called()

    def test_opg_allowed_premarket(self, opg_config, db, mock_alpaca):
        """OPG entry allowed when market is closed (pre-market)."""
        mock_alpaca.place_order.return_value = {"id": "opg-buy-001"}

        signals = _make_signals(
            entries=[
                {"ticker": "AAPL", "qty": 10, "report_price": 100.0, "stop_price": 90.0},
            ]
        )

        with patch("live.executor._is_market_hours_et", return_value=False):
            counts = execute_signals(
                opg_config,
                db,
                mock_alpaca,
                signals,
                TRADE_DATE,
                RUN_ID,
                skip_time_check=False,
                skip_poll=True,
            )

        assert counts["entries_executed"] == 1


class TestOPGAllPhaseRejected:
    def test_opg_all_phase_rejected(self):
        """entry_tif=opg + phase=all should sys.exit(6)."""
        with (
            patch(
                "sys.argv",
                [
                    "executor",
                    "--signals-file",
                    "dummy.json",
                    "--phase",
                    "all",
                    "--state-db",
                    ":memory:",
                ],
            ),
            patch(
                "live.executor.LiveConfig.from_manifest",
                return_value=LiveConfig(entry_tif="opg"),
            ),
        ):
            from live.executor import main

            with pytest.raises(SystemExit) as exc_info:
                main()
            assert exc_info.value.code == 6


class TestPollPhaseSkippedForDay:
    def test_poll_skipped_for_day_mode_no_pending(self, config, db, mock_alpaca):
        """execute_poll_phase() skips when entry_tif='day' and no pending orders."""
        result = execute_poll_phase(
            config=config,
            state_db=db,
            alpaca_client=mock_alpaca,
            trade_date="2026-01-01",
            run_id="test-poll-skip",
        )
        assert result == {
            "filled": 0,
            "stops_placed": 0,
            "unprotected": 0,
            "still_pending": 0,
        }
        mock_alpaca.get_order.assert_not_called()
        mock_alpaca.place_order.assert_not_called()
        # run_log に poll_skipped が記録されていることを確認
        with db._connect() as conn:
            row = conn.execute(
                "SELECT phase, status FROM run_log WHERE run_id = ?",
                ("test-poll-skip",),
            ).fetchone()
        assert row["phase"] == "poll_skipped"
        assert row["status"] == "completed"


class TestPollProcessesPendingDayOrders:
    def test_poll_processes_pending_day_orders(self, config, db, mock_alpaca):
        """DAY mode: poll phase processes pending orders, places stop, records position."""
        # Pre-create a pending entry order (placed by execute_signals in DAY mode)
        db.add_order(
            client_order_id=f"{TRADE_DATE}_LINC_entry_buy",
            ticker="LINC",
            side="buy",
            intent="entry",
            trade_date=TRADE_DATE,
            qty=10,
            alpaca_order_id="alp-linc-001",
            planned_stop_price=45.0,
        )

        mock_alpaca.get_order.return_value = {
            "status": "filled",
            "filled_avg_price": "50.0",
            "filled_qty": "10",
            "qty": "10",
        }
        mock_alpaca.place_order.return_value = {"id": "alp-stop-linc-001"}

        with patch("live.executor.POLL_INTERVAL", 0):
            counts = execute_poll_phase(
                config=config,
                state_db=db,
                alpaca_client=mock_alpaca,
                trade_date=TRADE_DATE,
                run_id="poll-day-001",
            )

        assert counts["filled"] == 1
        assert counts["stops_placed"] == 1
        assert counts["still_pending"] == 0

        # Verify stop was placed
        mock_alpaca.place_order.assert_called_once()
        call_kwargs = mock_alpaca.place_order.call_args.kwargs
        assert call_kwargs["type"] == "stop"
        assert call_kwargs["stop_price"] == 45.0
        assert call_kwargs["time_in_force"] == "gtc"

        # Verify position was recorded
        positions = db.get_open_positions()
        assert len(positions) == 1
        assert positions[0]["ticker"] == "LINC"
        assert positions[0]["entry_price"] == 50.0

    def test_poll_day_mode_idempotent(self, config, db, mock_alpaca):
        """DAY mode: second poll run with no pending orders skips cleanly."""
        # First run: process pending order
        db.add_order(
            client_order_id=f"{TRADE_DATE}_VIV_entry_buy",
            ticker="VIV",
            side="buy",
            intent="entry",
            trade_date=TRADE_DATE,
            qty=5,
            alpaca_order_id="alp-viv-001",
            planned_stop_price=20.0,
        )

        mock_alpaca.get_order.return_value = {
            "status": "filled",
            "filled_avg_price": "25.0",
            "filled_qty": "5",
            "qty": "5",
        }
        mock_alpaca.place_order.return_value = {"id": "alp-stop-viv-001"}

        with patch("live.executor.POLL_INTERVAL", 0):
            execute_poll_phase(
                config=config,
                state_db=db,
                alpaca_client=mock_alpaca,
                trade_date=TRADE_DATE,
                run_id="poll-day-first",
            )

        # Reset mocks
        mock_alpaca.reset_mock()

        # Second run: no pending orders remain
        result = execute_poll_phase(
            config=config,
            state_db=db,
            alpaca_client=mock_alpaca,
            trade_date=TRADE_DATE,
            run_id="poll-day-second",
        )

        assert result == {
            "filled": 0,
            "stops_placed": 0,
            "unprotected": 0,
            "still_pending": 0,
        }
        mock_alpaca.get_order.assert_not_called()
        mock_alpaca.place_order.assert_not_called()


class TestSkipPoll:
    def test_skip_poll(self, config, db, mock_alpaca):
        """skip_poll=True skips Phase E."""
        mock_alpaca.place_order.side_effect = [{"id": f"order-{i}"} for i in range(4)]

        signals = _make_signals(
            entries=[
                {"ticker": "AAPL", "qty": 10, "report_price": 100.0, "stop_price": 90.0},
            ]
        )

        counts = execute_signals(
            config,
            db,
            mock_alpaca,
            signals,
            TRADE_DATE,
            RUN_ID,
            skip_time_check=True,
            skip_poll=True,
        )

        assert counts["entries_executed"] == 1
        # get_order should NOT be called (polling skipped)
        mock_alpaca.get_order.assert_not_called()


class TestPlacePhaseSlotCalculation:
    def test_place_phase_slot_calculation(self, opg_config, db, mock_alpaca):
        """A confirmed sale frees one slot after DB reconciliation."""
        # Pre-create 19 open positions in DB
        for i in range(19):
            db.add_position(
                ticker=f"S{i}",
                entry_date="2026-02-10",
                entry_price=100.0,
                target_shares=10,
                actual_shares=10,
                invested=1000.0,
                stop_price=90.0,
                stop_order_id=f"stop-{i}",
                score=None,
                grade=None,
                grade_source=None,
                report_date=None,
                company_name=None,
                gap_size=None,
            )

        # 1 exit signal → should free up 1 slot
        mock_alpaca.place_order.side_effect = [
            {"id": "sell-001"},  # exit sell
            {"id": "opg-buy-001"},  # entry buy 1
            {"id": "opg-buy-002"},  # entry buy 2
        ]
        mock_alpaca.get_positions.return_value = [{"symbol": "S0", "qty": "10"}]
        mock_alpaca.get_order.side_effect = [fill("canceled", 0), fill()]

        signals = _make_signals(
            exits=[
                {
                    "ticker": "S0",
                    "position_id": 1,
                    "qty": 10,
                    "stop_order_id": "stop-0",
                }
            ],
            entries=[
                {"ticker": "NEW1", "qty": 10, "report_price": 100.0, "stop_price": 90.0},
                {"ticker": "NEW2", "qty": 10, "report_price": 100.0, "stop_price": 90.0},
            ],
        )

        with patch("live.executor.POLL_INTERVAL", 0):
            counts = execute_signals(
                opg_config,
                db,
                mock_alpaca,
                signals,
                TRADE_DATE,
                RUN_ID,
                skip_time_check=True,
                skip_poll=True,
            )

        # 19 positions - 1 exit = 18 open, max=20, so 2 slots available
        assert counts["exits_executed"] == 1
        assert counts["entries_executed"] == 2
        assert counts["skipped"] == 0


class TestPollPhaseIdempotent:
    def test_poll_phase_idempotent(self, opg_config, db, mock_alpaca):
        """Poll phase: existing stop means no duplicate placement."""
        # Pre-create a pending entry order
        db.add_order(
            client_order_id=f"{TRADE_DATE}_AAPL_entry_buy",
            ticker="AAPL",
            side="buy",
            intent="entry",
            trade_date=TRADE_DATE,
            qty=10,
            alpaca_order_id="alp-entry-001",
            planned_stop_price=90.0,
        )
        # Pre-create the stop order (already placed)
        db.add_order(
            client_order_id=f"{TRADE_DATE}_AAPL_stop_sell",
            ticker="AAPL",
            side="sell",
            intent="stop",
            trade_date=TRADE_DATE,
            qty=10,
            alpaca_order_id="alp-stop-001",
        )

        # Mock: entry order is filled
        mock_alpaca.get_order.return_value = {
            "status": "filled",
            "filled_avg_price": "100.0",
            "filled_qty": "10",
            "qty": "10",
        }

        mock_alpaca.get_order_by_client_id.return_value = {
            "id": "alp-stop-001",
            "client_order_id": f"{TRADE_DATE}_AAPL_stop_sell",
            "symbol": "AAPL",
            "side": "sell",
            "type": "stop",
            "qty": "10",
            "filled_qty": "0",
            "status": "new",
            "stop_price": "90.00",
        }

        with patch("live.executor.POLL_INTERVAL", 0):
            counts = execute_poll_phase(
                opg_config,
                db,
                mock_alpaca,
                TRADE_DATE,
                "poll-run-001",
            )

        assert counts["filled"] == 1
        assert counts["stops_placed"] == 1
        # place_order should NOT be called (stop already exists)
        mock_alpaca.place_order.assert_not_called()


class TestPollPhasePendingOrders:
    def test_poll_phase_processes_various_statuses(self, opg_config, db, mock_alpaca):
        """Poll phase correctly handles partially_filled and accepted orders."""
        # Add orders with different non-terminal statuses
        for status, cid in [
            ("accepted", f"{TRADE_DATE}_NVDA_entry_buy"),
            ("new", f"{TRADE_DATE}_AMD_entry_buy"),
        ]:
            oid = db.add_order(
                client_order_id=cid,
                ticker=cid.split("_")[1],
                side="buy",
                intent="entry",
                trade_date=TRADE_DATE,
                qty=10,
                alpaca_order_id=f"alp-{cid}",
                planned_stop_price=90.0,
            )
            db.update_order_status(oid, status=status)

        # Both get filled
        mock_alpaca.get_order.return_value = {
            "status": "filled",
            "filled_avg_price": "100.0",
            "filled_qty": "10",
            "qty": "10",
        }
        mock_alpaca.place_order.return_value = {"id": "stop-new-001"}

        with patch("live.executor.POLL_INTERVAL", 0):
            counts = execute_poll_phase(
                opg_config,
                db,
                mock_alpaca,
                TRADE_DATE,
                "poll-run-002",
            )

        assert counts["filled"] == 2
        assert counts["stops_placed"] == 2


class TestPollPhaseNullStopPrice:
    def test_poll_phase_null_stop_price(self, opg_config, db, mock_alpaca):
        """Poll phase: NULL planned_stop_price → CRITICAL log, no stop placed."""
        # Add entry order without planned_stop_price
        db.add_order(
            client_order_id=f"{TRADE_DATE}_AAPL_entry_buy",
            ticker="AAPL",
            side="buy",
            intent="entry",
            trade_date=TRADE_DATE,
            qty=10,
            alpaca_order_id="alp-entry-001",
            planned_stop_price=None,  # NULL
        )

        mock_alpaca.get_order.return_value = {
            "status": "filled",
            "filled_avg_price": "100.0",
            "filled_qty": "10",
            "qty": "10",
        }

        with patch("live.executor.POLL_INTERVAL", 0):
            counts = execute_poll_phase(
                opg_config,
                db,
                mock_alpaca,
                TRADE_DATE,
                "poll-run-003",
            )

        assert counts["filled"] == 1
        assert counts["unprotected"] == 1
        assert counts["stops_placed"] == 0
        # No stop order should be placed
        mock_alpaca.place_order.assert_not_called()


class TestIsMarketHoursET:
    def test_premarket(self):
        """6:00 ET is not market hours."""
        from datetime import datetime as real_dt
        from zoneinfo import ZoneInfo

        et = ZoneInfo("America/New_York")
        fake_time = real_dt(2026, 2, 17, 6, 0, tzinfo=et)
        with patch("live.executor.datetime") as mock_dt:
            mock_dt.now.return_value = fake_time
            mock_dt.fromisoformat = real_dt.fromisoformat
            result = _is_market_hours_et(None)
        assert result is False

    def test_during_market(self):
        """10:00 ET is market hours."""
        from datetime import datetime as real_dt
        from zoneinfo import ZoneInfo

        et = ZoneInfo("America/New_York")
        fake_time = real_dt(2026, 2, 17, 10, 0, tzinfo=et)
        with patch("live.executor.datetime") as mock_dt:
            mock_dt.now.return_value = fake_time
            mock_dt.fromisoformat = real_dt.fromisoformat
            result = _is_market_hours_et(None)
        assert result is True

    def test_after_market(self):
        """20:00 ET is not market hours."""
        from datetime import datetime as real_dt
        from zoneinfo import ZoneInfo

        et = ZoneInfo("America/New_York")
        fake_time = real_dt(2026, 2, 17, 20, 0, tzinfo=et)
        with patch("live.executor.datetime") as mock_dt:
            mock_dt.now.return_value = fake_time
            mock_dt.fromisoformat = real_dt.fromisoformat
            result = _is_market_hours_et(None)
        assert result is False


class TestExitIdempotentTerminalNotCounted:
    """Finding 3: Terminal-status exit orders should not inflate slot calculation."""

    def test_terminal_exit_not_counted(self, opg_config, db, mock_alpaca):
        """Idempotent skip of terminal exit order does not count as exits_executed."""
        # Pre-create 20 open positions in DB
        for i in range(20):
            db.add_position(
                ticker=f"S{i}",
                entry_date="2026-02-10",
                entry_price=100.0,
                target_shares=10,
                actual_shares=10,
                invested=1000.0,
                stop_price=90.0,
                stop_order_id=f"stop-{i}",
                score=None,
                grade=None,
                grade_source=None,
                report_date=None,
                company_name=None,
                gap_size=None,
            )

        # Pre-insert a terminal (filled) exit order in DB
        oid = db.add_order(
            client_order_id=f"{TRADE_DATE}_S0_exit_sell",
            ticker="S0",
            side="sell",
            intent="exit",
            trade_date=TRADE_DATE,
            qty=10,
        )
        db.update_order_status(oid, status="filled", fill_price=100.0, filled_qty=10)

        signals = _make_signals(
            exits=[
                {
                    "ticker": "S0",
                    "position_id": 1,
                    "qty": 10,
                    "stop_order_id": None,
                }
            ],
            entries=[
                {"ticker": "NEW1", "qty": 10, "report_price": 100.0, "stop_price": 90.0},
            ],
        )

        counts = execute_signals(
            opg_config,
            db,
            mock_alpaca,
            signals,
            TRADE_DATE,
            RUN_ID,
            skip_time_check=True,
            skip_poll=True,
        )

        # Terminal exit order should NOT free a slot
        # 20 open positions - 0 real exits = 20, max=20, 0 slots
        assert counts["exits_executed"] == 0
        assert counts["entries_executed"] == 0
        assert counts["skipped"] == 1


class TestPollOrdersDoneForDay:
    """Finding 4: _poll_orders handles done_for_day/suspended as terminal."""

    def test_done_for_day_is_terminal(self, config, db, mock_alpaca):
        """done_for_day status is treated as terminal in _poll_orders."""
        from live.executor import _poll_orders

        db_oid = db.add_order(
            client_order_id="test-dfd",
            ticker="AAPL",
            side="buy",
            intent="entry",
            trade_date=TRADE_DATE,
            qty=10,
            alpaca_order_id="alp-dfd-001",
        )

        mock_alpaca.get_order.return_value = {
            "status": "done_for_day",
            "reject_reason": None,
            "qty": "10",
        }

        orders = [
            {
                "alpaca_order_id": "alp-dfd-001",
                "db_order_id": db_oid,
                "ticker": "AAPL",
            }
        ]

        with patch("live.executor.POLL_INTERVAL", 0):
            results = _poll_orders(mock_alpaca, db, orders, poll_timeout=5)

        # done_for_day should be in results (terminal)
        assert "alp-dfd-001" in results
        order = db.get_order_by_client_id("test-dfd")
        assert order["status"] == "done_for_day"


class TestPollPhaseReplacesTerminalStop:
    """Finding 5: Poll phase re-places stop when existing stop is terminal."""

    def test_replaces_canceled_stop(self, opg_config, db, mock_alpaca):
        """If existing stop is canceled, poll phase re-places it."""
        # Pre-create a pending entry order
        db.add_order(
            client_order_id=f"{TRADE_DATE}_AAPL_entry_buy",
            ticker="AAPL",
            side="buy",
            intent="entry",
            trade_date=TRADE_DATE,
            qty=10,
            alpaca_order_id="alp-entry-001",
            planned_stop_price=90.0,
        )
        # Pre-create a CANCELED stop order
        oid = db.add_order(
            client_order_id=f"{TRADE_DATE}_AAPL_stop_sell",
            ticker="AAPL",
            side="sell",
            intent="stop",
            trade_date=TRADE_DATE,
            qty=10,
            alpaca_order_id="alp-stop-canceled",
        )
        db.update_order_status(oid, status="canceled", reject_reason="user_canceled")

        # Mock: entry order is filled
        mock_alpaca.get_order.return_value = {
            "status": "filled",
            "filled_avg_price": "100.0",
            "filled_qty": "10",
            "qty": "10",
        }
        mock_alpaca.place_order.return_value = {"id": "alp-stop-retry-001"}

        with patch("live.executor.POLL_INTERVAL", 0):
            counts = execute_poll_phase(
                opg_config,
                db,
                mock_alpaca,
                TRADE_DATE,
                "poll-run-retry",
            )

        assert counts["filled"] == 1
        assert counts["stops_placed"] == 1
        # place_order SHOULD be called to re-place the stop
        mock_alpaca.place_order.assert_called_once()
        call_kwargs = mock_alpaca.place_order.call_args.kwargs
        assert call_kwargs["type"] == "stop"
        assert call_kwargs["stop_price"] == 90.0
        # Uses retry client_order_id
        assert "retry" in call_kwargs["client_order_id"]


class TestAlpacaIdempotentTerminalNotCounted:
    """Finding: Alpaca-side idempotent check must not count terminal orders."""

    def test_alpaca_terminal_exit_not_counted(self, opg_config, db, mock_alpaca):
        """Alpaca has a canceled sell order — should NOT free a slot."""
        # Position open in DB
        pid = db.add_position(
            ticker="TSLA",
            entry_date=TRADE_DATE,
            entry_price=200.0,
            target_shares=5,
            actual_shares=5,
            invested=1000.0,
            stop_price=180.0,
            stop_order_id=None,
            score=None,
            grade=None,
            grade_source=None,
            report_date=None,
            company_name=None,
            gap_size=None,
        )
        signals = {
            "trade_date": TRADE_DATE,
            "strategy": "nwl_p4",
            "signal_role": "execution",
            "exits": [{"ticker": "TSLA", "position_id": pid, "reason": "trend_break", "qty": 5}],
            "entries": [],
        }

        # DB has no order, but Alpaca returns a CANCELED sell order
        mock_alpaca.get_order_by_client_id.return_value = {
            "id": "alp-sell-old",
            "symbol": "TSLA",
            "side": "sell",
            "qty": "5",
            "filled_qty": "0",
            "status": "canceled",
            "client_order_id": f"{TRADE_DATE}_TSLA_exit_sell",
        }

        counts = execute_signals(
            opg_config,
            db,
            mock_alpaca,
            signals,
            trade_date=TRADE_DATE,
            run_id="test-alpaca-term",
            skip_poll=True,
        )

        # The exit was NOT actually executed (order is terminal/canceled)
        assert counts["exits_executed"] == 0
        assert db.get_order_by_client_id(f"{TRADE_DATE}_TSLA_exit_sell")["status"] == "canceled"
        assert db.is_kill_switch_on()


class TestAlpacaExitFilledRecovery:
    """Crash recovery: exit order filled on Alpaca but not recorded in DB."""

    def test_alpaca_exit_filled_closes_position(self, opg_config, db, mock_alpaca):
        """When Alpaca has a filled sell order, close position in DB."""
        pid = db.add_position(
            ticker="TSLA",
            entry_date=TRADE_DATE,
            entry_price=200.0,
            target_shares=5,
            actual_shares=5,
            invested=1000.0,
            stop_price=180.0,
            stop_order_id=None,
            score=None,
            grade=None,
            grade_source=None,
            report_date=None,
            company_name=None,
            gap_size=None,
        )
        signals = {
            "trade_date": TRADE_DATE,
            "strategy": "nwl_p4",
            "signal_role": "execution",
            "exits": [
                {
                    "ticker": "TSLA",
                    "position_id": pid,
                    "reason": "trend_break",
                    "qty": 5,
                    "entry_price": 200.0,
                }
            ],
            "entries": [],
        }

        mock_alpaca.get_order_by_client_id.return_value = {
            "id": "alp-sell-filled",
            "symbol": "TSLA",
            "side": "sell",
            "qty": "5",
            "client_order_id": f"{TRADE_DATE}_TSLA_exit_sell",
            "status": "filled",
            "filled_avg_price": "195.00",
            "filled_qty": "5",
        }

        counts = execute_signals(
            opg_config,
            db,
            mock_alpaca,
            signals,
            trade_date=TRADE_DATE,
            run_id="test-exit-recovery",
            skip_poll=True,
        )

        assert counts["exits_executed"] == 1
        open_pos = db.get_open_positions()
        assert len(open_pos) == 0

    def test_alpaca_exit_filled_no_price_leaves_open(self, opg_config, db, mock_alpaca):
        """When filled but price unavailable, leave position open."""
        pid = db.add_position(
            ticker="TSLA",
            entry_date=TRADE_DATE,
            entry_price=200.0,
            target_shares=5,
            actual_shares=5,
            invested=1000.0,
            stop_price=180.0,
            stop_order_id=None,
            score=None,
            grade=None,
            grade_source=None,
            report_date=None,
            company_name=None,
            gap_size=None,
        )
        signals = {
            "trade_date": TRADE_DATE,
            "strategy": "nwl_p4",
            "signal_role": "execution",
            "exits": [
                {
                    "ticker": "TSLA",
                    "position_id": pid,
                    "reason": "trend_break",
                    "qty": 5,
                    "entry_price": 200.0,
                }
            ],
            "entries": [],
        }

        mock_alpaca.get_order_by_client_id.return_value = {
            "id": "alp-sell-filled",
            "symbol": "TSLA",
            "side": "sell",
            "qty": "5",
            "client_order_id": f"{TRADE_DATE}_TSLA_exit_sell",
            "status": "filled",
            "filled_avg_price": None,
            "filled_qty": "5",
        }

        counts = execute_signals(
            opg_config,
            db,
            mock_alpaca,
            signals,
            trade_date=TRADE_DATE,
            run_id="test-exit-no-price",
            skip_poll=True,
        )

        # exits_executed NOT incremented when close_position was not called
        assert counts["exits_executed"] == 0
        # Position left open because exit price unavailable
        open_pos = db.get_open_positions()
        assert len(open_pos) == 1


class TestPollDayModeSingleQuery:
    """M1: get_pending_orders is called exactly once, not twice."""

    def test_poll_day_mode_single_query(self, config, db, mock_alpaca):
        """DAY mode poll phase queries get_pending_orders only once."""
        # Pre-create a pending entry order
        db.add_order(
            client_order_id=f"{TRADE_DATE}_LINC_entry_buy",
            ticker="LINC",
            side="buy",
            intent="entry",
            trade_date=TRADE_DATE,
            qty=10,
            alpaca_order_id="alp-linc-001",
            planned_stop_price=45.0,
        )

        mock_alpaca.get_order.return_value = {
            "status": "filled",
            "filled_avg_price": "50.0",
            "filled_qty": "10",
            "qty": "10",
        }
        mock_alpaca.place_order.return_value = {"id": "alp-stop-001"}

        with (
            patch("live.executor.POLL_INTERVAL", 0),
            patch.object(db, "get_pending_orders", wraps=db.get_pending_orders) as spy,
        ):
            execute_poll_phase(
                config=config,
                state_db=db,
                alpaca_client=mock_alpaca,
                trade_date=TRADE_DATE,
                run_id="poll-single-query",
            )

        # get_pending_orders must be called exactly once (not twice)
        assert spy.call_count == 1


def pending_buy(db, symbol):
    db.add_order(
        client_order_id=f"{TRADE_DATE}_{symbol}_entry_buy",
        ticker=symbol,
        side="buy",
        intent="entry",
        trade_date=TRADE_DATE,
        qty=10,
        alpaca_order_id=symbol,
        planned_stop_price=90.0,
    )


def fill(status="filled", qty=10):
    return {"status": status, "filled_qty": str(qty), "qty": "10", "filled_avg_price": "100.0"}


def test_later_fill_protected_after_failure(db, mock_alpaca, opg_config, alert):
    mock_alpaca.get_positions.return_value = [{"symbol": "BBB", "qty": "10", "side": "long"}]
    pending_buy(db, "AAA")
    mock_alpaca.get_order.return_value = fill()
    mock_alpaca.place_order.side_effect = [RuntimeError("stop failed"), {"id": "safe"}]
    with patch("live.executor.time.sleep"):
        first = execute_poll_phase(opg_config, db, mock_alpaca, TRADE_DATE, "p1")
        assert first["unprotected"] == 1
        assert db.is_kill_switch_on()
        alert.assert_called_once()
        pending_buy(db, "BBB")
        second = execute_poll_phase(opg_config, db, mock_alpaca, TRADE_DATE, "p2")
        assert second["stops_placed"] == 1
        assert db.is_kill_switch_on()
        assert mock_alpaca.place_order.call_args.kwargs["symbol"] == "BBB"
        assert mock_alpaca.place_order.call_args.kwargs["type"] == "stop"


@pytest.mark.parametrize(
    ("status", "shares"), [("canceled", 4), ("filled", 10), ("pending_cancel", 4)]
)
def test_partial_reconciliation(db, mock_alpaca, opg_config, alert, status, shares):
    pending_buy(db, "ABC")
    mock_alpaca.get_order.side_effect = [fill("partially_filled", 3), fill(status, shares)]
    mock_alpaca.place_order.return_value = {"id": "safe"}
    with patch("live.executor.time.sleep"):
        execute_poll_phase(opg_config, db, mock_alpaca, TRADE_DATE, "poll", poll_timeout=1)
    mock_alpaca.cancel_order.assert_called_once_with("ABC")
    if status == "pending_cancel":
        assert db.is_kill_switch_on()
        alert.assert_called_once()
        mock_alpaca.place_order.assert_not_called()
        assert db.get_pending_orders(TRADE_DATE)
    else:
        assert mock_alpaca.place_order.call_args.kwargs["qty"] == shares
        assert db.get_open_positions()[0]["actual_shares"] == shares
        assert not db.get_pending_orders(TRADE_DATE, intent="entry")


@pytest.mark.parametrize("status", ["expired", "canceled"])
def test_terminal_stop_then_sell_failure(config, db, mock_alpaca, alert, status):
    pid = db.add_position(
        ticker="ABC",
        entry_date=TRADE_DATE,
        entry_price=100,
        target_shares=10,
        actual_shares=10,
        invested=1000,
        stop_price=90,
        stop_order_id="old",
        score=None,
        grade=None,
        grade_source=None,
        report_date=None,
        company_name=None,
        gap_size=None,
    )
    mock_alpaca.get_positions.return_value = [{"symbol": "ABC", "qty": "10"}]
    mock_alpaca.cancel_order.side_effect = _make_http_error(422, {"code": 42210000})
    mock_alpaca.get_order.return_value = fill(status, 0)
    mock_alpaca.place_order.side_effect = RuntimeError("sell failed")
    signals = _make_signals(
        exits=[
            {
                "ticker": "ABC",
                "qty": 10,
                "position_id": pid,
                "stop_order_id": "old",
                "entry_price": 100,
            }
        ],
        entries=[{"ticker": "XYZ", "qty": 10, "report_price": 100, "stop_price": 90}],
    )
    execute_signals(config, db, mock_alpaca, signals, TRADE_DATE, RUN_ID, skip_time_check=True)
    mock_alpaca.place_order.assert_called_once()
    assert mock_alpaca.place_order.call_args.kwargs["side"] == "sell"
    assert db.get_open_positions()[0]["stop_order_id"] is None
    assert db.is_kill_switch_on()
    alert.assert_called_once()


@pytest.mark.parametrize(
    ("ask", "qty"), [(1000, 10), (100, 111), (float("nan"), 10), (0, 10), (TimeoutError(), 10)]
)
def test_unsafe_entry_blocked(config, db, mock_alpaca, ask, qty):
    mock_alpaca.latest_ask.side_effect = [ask]
    signals = _make_signals(
        entries=[{"ticker": "ABC", "qty": qty, "report_price": 100, "stop_price": 90}]
    )
    counts = execute_signals(
        config, db, mock_alpaca, signals, TRADE_DATE, RUN_ID, skip_time_check=True
    )
    assert counts["skipped"] == 1
    mock_alpaca.place_order.assert_not_called()


def test_alert_command_uses_ticker_and_quantity():
    with patch("subprocess.run") as send:
        _send_kill_switch_alert("XYZ", RuntimeError("cannot protect"), 4, 10, 100.0)
    send.assert_called_once()
    args = send.call_args.args[0]
    assert "XYZ" in args[args.index("--subject") + 1]
    assert "4 of 10" in args[args.index("--alert-text") + 1]


def test_rotation_rejects_bad_candidate_before_cancel(config, db, mock_alpaca):
    signals = _make_signals(
        exits=[{"ticker": "OLD", "qty": 10, "reason": "rotated_out", "stop_order_id": "old-stop"}],
        entries=[{"ticker": "XYZ", "qty": 10, "report_price": 10, "stop_price": 9}],
    )
    execute_signals(config, db, mock_alpaca, signals, TRADE_DATE, RUN_ID, skip_time_check=True)
    mock_alpaca.cancel_order.assert_not_called()
    mock_alpaca.place_order.assert_not_called()


@pytest.mark.parametrize("verified", [True, False])
def test_legacy_attached_stop_never_duplicated(verified, db, config, mock_alpaca, alert):
    pending_buy(db, "ABC")
    leg = {"id": "attached", "side": "sell", "type": "stop", "qty": "10", "status": "new"}
    mock_alpaca.get_order.return_value = {
        **fill(),
        "order_class": "oto",
        "legs": [leg] if verified else [],
    }
    with patch("live.executor.time.sleep"):
        execute_poll_phase(config, db, mock_alpaca, TRADE_DATE, "legacy")
    mock_alpaca.place_order.assert_not_called()
    if verified:
        assert db.get_open_positions()[0]["stop_order_id"] == "attached"
        alert.assert_not_called()
    else:
        assert db.is_kill_switch_on()
        alert.assert_called_once()


def test_no_second_buy_on_uncertain_submission(config, db, mock_alpaca):
    mock_alpaca.place_order.side_effect = TimeoutError()
    entry = {"ticker": "ABC", "qty": 10, "report_price": 100, "stop_price": 90}
    execute_signals(
        config,
        db,
        mock_alpaca,
        _make_signals(entries=[entry]),
        TRADE_DATE,
        RUN_ID,
        skip_time_check=True,
    )
    mock_alpaca.place_order.assert_called_once()
    assert mock_alpaca.place_order.call_args.kwargs["time_in_force"] == "day"


def _broker_buy(**fields):
    return {
        **fill(),
        "id": "entry-abc",
        "client_order_id": f"{TRADE_DATE}_ABC_entry_buy",
        "symbol": "ABC",
        "side": "buy",
        "type": "market",
        **fields,
    }


def _entry(symbol="ABC"):
    return {"ticker": symbol, "qty": 10, "report_price": 100, "stop_price": 90}


def test_lost_buy_response_recovers_once_and_protects_partial(config, db, mock_alpaca, alert):
    mock_alpaca.get_positions.return_value = [{"symbol": "ABC", "qty": "3", "side": "long"}]
    """A timeout can hide an accepted order, including a subsequently canceled partial."""
    broker_buy = _broker_buy(status="canceled", filled_qty="3")
    mock_alpaca.get_order_by_client_id.side_effect = [None, broker_buy]
    mock_alpaca.place_order.side_effect = [TimeoutError(), {"id": "stop-abc"}]
    mock_alpaca.get_order.return_value = broker_buy
    signals = _make_signals(entries=[_entry()])
    with patch("live.executor.time.sleep"):
        counts = execute_signals(config, db, mock_alpaca, signals, TRADE_DATE, RUN_ID)
        execute_signals(config, db, mock_alpaca, signals, TRADE_DATE, "repeat")
        execute_poll_phase(config, db, mock_alpaca, TRADE_DATE, "poll")
    assert counts["entries_executed"] == 1
    order = db.get_order_by_client_id(broker_buy["client_order_id"])
    assert order["alpaca_order_id"] == "entry-abc"
    assert order["planned_stop_price"] == 90
    assert order["filled_qty"] == 3
    assert db.get_open_positions()[0]["actual_shares"] == 3
    calls = [c.kwargs for c in mock_alpaca.place_order.call_args_list]
    assert [(c["side"], c["qty"]) for c in calls] == [("buy", 10), ("sell", 3)]
    assert calls[1]["type"] == "stop"
    alert.assert_not_called()


def test_recover_broker_only_buy_before_fresh_entry_guards(config, db, mock_alpaca, alert):
    """Even a full account or stale quote must not block protection of an existing fill."""
    mock_alpaca.get_positions.return_value = [{"symbol": "ABC", "qty": "10", "side": "long"}] + [
        {"symbol": f"OTHER{i}"} for i in range(config.max_positions - 1)
    ]
    mock_alpaca.latest_ask.side_effect = TimeoutError()
    mock_alpaca.get_order_by_client_id.return_value = _broker_buy()
    mock_alpaca.get_order.return_value = _broker_buy()
    mock_alpaca.place_order.return_value = {"id": "stop-abc"}
    with patch("live.executor.time.sleep"):
        execute_signals(
            config, db, mock_alpaca, _make_signals(entries=[_entry()]), TRADE_DATE, RUN_ID
        )
    mock_alpaca.latest_ask.assert_not_called()
    mock_alpaca.place_order.assert_called_once()
    assert mock_alpaca.place_order.call_args.kwargs["type"] == "stop"
    assert db.get_open_positions()[0]["stop_order_id"] == "stop-abc"
    assert db.get_order_by_client_id(f"{TRADE_DATE}_ABC_entry_buy")["status"] == "filled"
    alert.assert_not_called()


@pytest.mark.parametrize("lookup", [None, TimeoutError(), _broker_buy(symbol="OTHER")])
def test_unconfirmed_entry_persists_halts_then_poll_recovers(
    opg_config, mock_alpaca, alert, tmp_path, lookup
):
    mock_alpaca.get_positions.return_value = [{"symbol": "ABC", "qty": "10", "side": "long"}]
    path = str(tmp_path / "orders.db")
    db = StateDB(path)

    persisted_plans = []

    def lose_response(**kwargs):
        # Check durability before the request leaves the process.
        persisted_plans.append(StateDB(path).get_order_by_client_id(kwargs["client_order_id"]))
        raise TimeoutError

    mock_alpaca.get_order_by_client_id.side_effect = [None, lookup, _broker_buy()]
    mock_alpaca.place_order.side_effect = lose_response
    execute_signals(
        opg_config,
        db,
        mock_alpaca,
        _make_signals(entries=[_entry(), _entry("DEF")]),
        TRADE_DATE,
        RUN_ID,
        skip_time_check=True,
        skip_poll=True,
    )
    mock_alpaca.place_order.assert_called_once()
    assert persisted_plans[0]["planned_stop_price"] == 90
    assert db.is_kill_switch_on()
    alert.assert_called_once()
    assert len(db.get_pending_orders(TRADE_DATE)) == 1
    assert db.get_pending_orders(TRADE_DATE)[0]["alpaca_order_id"] is None
    # A new process with no signal file can find the fill even under the kill switch.
    db = StateDB(path)
    mock_alpaca.place_order.side_effect = None
    mock_alpaca.place_order.return_value = {"id": "stop-abc"}
    mock_alpaca.get_order.return_value = _broker_buy()
    with patch("live.executor.time.sleep"):
        counts = execute_poll_phase(opg_config, db, mock_alpaca, TRADE_DATE, "poll")
        execute_poll_phase(opg_config, db, mock_alpaca, TRADE_DATE, "repeat-poll")
    assert counts["stops_placed"] == 1
    assert db.is_kill_switch_on()
    assert (
        db.get_order_by_client_id(f"{TRADE_DATE}_ABC_entry_buy")["alpaca_order_id"] == "entry-abc"
    )
    assert mock_alpaca.place_order.call_count == 2
    assert mock_alpaca.place_order.call_args.kwargs["side"] == "sell"
    assert db.get_open_positions()[0]["actual_shares"] == 10


@pytest.mark.parametrize(
    "fields",
    [
        {"client_order_id": "other"},
        {"side": "sell"},
        {"qty": "5"},
        {"id": ""},
        {"order_class": "bracket"},
    ],
)
def test_refuse_unverified_broker_buy(config, db, mock_alpaca, alert, fields):
    mock_alpaca.get_order_by_client_id.return_value = _broker_buy(**fields)
    execute_signals(
        config,
        db,
        mock_alpaca,
        _make_signals(entries=[_entry(), _entry("DEF")]),
        TRADE_DATE,
        RUN_ID,
    )
    assert db.is_kill_switch_on()
    alert.assert_called_once()
    mock_alpaca.place_order.assert_not_called()
    assert not db.get_open_positions()


def test_retry_missing_ack_uses_original_plan_and_confirmed_fill(config, db, mock_alpaca, alert):
    mock_alpaca.get_positions.return_value = [{"symbol": "ABC", "qty": "10", "side": "long"}]
    # Simulate interruption after POST, before persisting the acknowledgement.
    db.add_order(
        f"{TRADE_DATE}_ABC_entry_buy",
        "ABC",
        "buy",
        "entry",
        TRADE_DATE,
        10,
        planned_stop_price=90,
    )
    mock_alpaca.get_order_by_client_id.return_value = _broker_buy()
    mock_alpaca.get_order.side_effect = TimeoutError
    mock_alpaca.place_order.return_value = {"id": "stop-abc"}
    edited_entry = {**_entry(), "stop_price": 100, "qty": 12}
    with patch("live.executor.time.sleep"):
        execute_signals(
            config,
            db,
            mock_alpaca,
            _make_signals(entries=[edited_entry]),
            TRADE_DATE,
            RUN_ID,
        )
    mock_alpaca.place_order.assert_called_once()
    stop = mock_alpaca.place_order.call_args.kwargs
    assert (stop["type"], stop["qty"], stop["stop_price"]) == ("stop", 10, 90)
    alert.assert_not_called()


def test_poll_unverified_buy_keeps_pending_and_continues_other_protection(
    config, db, mock_alpaca, alert
):
    mock_alpaca.get_positions.return_value = [{"symbol": "DEF", "qty": "10", "side": "long"}]
    db.add_order(
        f"{TRADE_DATE}_ABC_entry_buy",
        "ABC",
        "buy",
        "entry",
        TRADE_DATE,
        10,
        planned_stop_price=90,
    )
    pending_buy(db, "DEF")
    mock_alpaca.get_order_by_client_id.return_value = _broker_buy(filled_qty="100")
    mock_alpaca.get_order.return_value = fill()
    mock_alpaca.place_order.return_value = {"id": "stop-def"}
    with patch("live.executor.time.sleep"):
        counts = execute_poll_phase(config, db, mock_alpaca, TRADE_DATE, RUN_ID)
    assert db.is_kill_switch_on()
    assert counts["still_pending"] == 1
    alert.assert_called_once()
    assert db.get_pending_orders(TRADE_DATE, intent="entry")[0]["alpaca_order_id"] is None
    mock_alpaca.place_order.assert_called_once()
    assert mock_alpaca.place_order.call_args.kwargs["symbol"] == "DEF"


def test_place_protects_already_filled_recovered_buy(opg_config, db, mock_alpaca, alert):
    mock_alpaca.get_positions.return_value = [{"symbol": "ABC", "qty": "10", "side": "long"}]
    mock_alpaca.get_order_by_client_id.side_effect = [None, _broker_buy()]
    mock_alpaca.place_order.side_effect = [TimeoutError(), {"id": "stop-abc"}]
    mock_alpaca.get_order.side_effect = TimeoutError
    with patch("live.executor.time.sleep"):
        execute_signals(
            opg_config,
            db,
            mock_alpaca,
            _make_signals(entries=[_entry()]),
            TRADE_DATE,
            RUN_ID,
            skip_time_check=True,
            skip_poll=True,
        )
    mock_alpaca.get_order.assert_not_called()
    assert mock_alpaca.place_order.call_count == 2
    assert mock_alpaca.place_order.call_args.kwargs["type"] == "stop"
    assert db.get_open_positions()[0]["stop_order_id"] == "stop-abc"
    assert not db.get_pending_orders(TRADE_DATE, intent="entry")
    alert.assert_not_called()


@pytest.mark.parametrize("remaining", [10, 0, 5])
def test_next_day_reconciles_late_ack_only_against_open_exposure(
    config, db, mock_alpaca, alert, remaining
):
    next_day = "2026-02-18"
    mock_alpaca.get_order_by_client_id.side_effect = [None, None, None, _broker_buy()]
    mock_alpaca.place_order.side_effect = [TimeoutError(), {"id": "stop-abc"}]
    execute_signals(config, db, mock_alpaca, _make_signals(entries=[_entry()]), TRADE_DATE, RUN_ID)
    counts = execute_poll_phase(config, db, mock_alpaca, TRADE_DATE, "same-day")
    assert counts["still_pending"] == 1
    assert db.is_kill_switch_on()
    assert not db.get_pending_orders(next_day)
    mock_alpaca.get_positions.return_value = (
        [{"symbol": "ABC", "qty": str(remaining), "side": "long"}] if remaining else []
    )
    alert.reset_mock()
    with patch("live.executor.time.sleep"):
        counts = execute_poll_phase(config, db, mock_alpaca, next_day, "next-day")
    if remaining != 10:
        mock_alpaca.place_order.assert_called_once()
        alert.assert_called_once()
        assert counts["unprotected"] == 1
        return
    assert counts["stops_placed"] == 1
    assert mock_alpaca.place_order.call_count == 2
    stop_id = f"{TRADE_DATE}_ABC_stop_sell"
    assert mock_alpaca.place_order.call_args.kwargs["client_order_id"] == stop_id
    assert db.get_order_by_client_id(stop_id)["trade_date"] == TRADE_DATE
    assert db.get_open_positions()[0]["entry_date"] == TRADE_DATE
    assert db.is_kill_switch_on()
    alert.assert_not_called()


def test_recovered_entry_remains_pollable_until_stop_recorded(config, db, mock_alpaca, alert):
    mock_alpaca.get_positions.return_value = [{"symbol": "ABC", "qty": "10", "side": "long"}]
    db.add_order(
        f"{TRADE_DATE}_ABC_entry_buy",
        "ABC",
        "buy",
        "entry",
        TRADE_DATE,
        10,
        planned_stop_price=90,
    )
    mock_alpaca.get_order_by_client_id.side_effect = [_broker_buy(), None]
    mock_alpaca.get_order.return_value = _broker_buy()
    mock_alpaca.place_order.side_effect = [KeyboardInterrupt(), {"id": "stop-abc"}]
    with patch("live.executor.time.sleep"):
        with pytest.raises(KeyboardInterrupt):
            execute_poll_phase(config, db, mock_alpaca, TRADE_DATE, "interruption")
        assert len(db.get_pending_orders(TRADE_DATE, intent="entry")) == 1
        counts = execute_poll_phase(config, db, mock_alpaca, TRADE_DATE, "restart")
    assert counts["stops_placed"] == 1
    assert db.get_open_positions()[0]["stop_order_id"] == "stop-abc"
    assert not db.get_pending_orders(TRADE_DATE, intent="entry")
    alert.assert_not_called()


@pytest.mark.parametrize("status", ["new", "filled", "partially_filled"])
def test_restart_checks_if_stop_post_was_accepted(config, db, mock_alpaca, alert, status):
    mock_alpaca.get_positions.return_value = [{"symbol": "ABC", "qty": "10", "side": "long"}]
    pending_buy(db, "ABC")
    mock_alpaca.get_order.return_value = _broker_buy(id="ABC")
    mock_alpaca.place_order.side_effect = KeyboardInterrupt
    with patch("live.executor.time.sleep"), pytest.raises(KeyboardInterrupt):
        execute_poll_phase(config, db, mock_alpaca, TRADE_DATE, "lost-stop-response")
    stop_id = f"{TRADE_DATE}_ABC_stop_sell"
    mock_alpaca.get_order_by_client_id.return_value = {
        "id": "broker-stop",
        "client_order_id": stop_id,
        "status": status,
        "side": "sell",
        "type": "stop",
        "symbol": "ABC",
        "qty": "10",
        "stop_price": "90.00",
        "filled_qty": "0" if status == "new" else "2",
    }
    with patch("live.executor.time.sleep"):
        execute_poll_phase(config, db, mock_alpaca, TRADE_DATE, "resume")
    mock_alpaca.place_order.assert_called_once()
    if status == "new":
        assert db.get_open_positions()[0]["stop_order_id"] == "broker-stop"
        alert.assert_not_called()
    else:
        assert db.is_kill_switch_on()
        alert.assert_called_once()


def test_prior_buy_with_late_broker_id_still_polled(config, db, mock_alpaca, alert):
    mock_alpaca.get_order_by_client_id.side_effect = [
        None,
        None,
        _broker_buy(status="new", filled_qty="0"),
    ]
    mock_alpaca.place_order.side_effect = [TimeoutError(), {"id": "stop-abc"}]
    execute_signals(config, db, mock_alpaca, _make_signals(entries=[_entry()]), TRADE_DATE, RUN_ID)
    with patch("live.executor.time.sleep"):
        first = execute_poll_phase(config, db, mock_alpaca, TRADE_DATE, "ack", poll_timeout=1)
        assert first["still_pending"] == 1
        assert db.get_pending_orders(TRADE_DATE)[0]["alpaca_order_id"] == "entry-abc"
        mock_alpaca.get_order.return_value = _broker_buy()
        mock_alpaca.get_positions.return_value = [{"symbol": "ABC", "qty": "10", "side": "long"}]
        counts = execute_poll_phase(config, db, mock_alpaca, "2026-02-18", "next")
        assert counts["stops_placed"] == 1
        assert mock_alpaca.place_order.call_count == 2
        assert (
            mock_alpaca.place_order.call_args.kwargs["client_order_id"]
            == f"{TRADE_DATE}_ABC_stop_sell"
        )


@pytest.mark.parametrize("status", ["new", "expired", "filled", "mismatch"])
def test_restart_rechecks_persisted_stop(config, db, mock_alpaca, alert, status):
    mock_alpaca.get_positions.return_value = [{"symbol": "ABC", "qty": "10", "side": "long"}]
    pending_buy(db, "ABC")
    row = db.get_pending_orders(TRADE_DATE)[0]
    db.update_order_status(row["order_id"], "protection_pending", filled_qty=10)
    stop_id = f"{TRADE_DATE}_ABC_stop_sell"
    db.add_order(stop_id, "ABC", "sell", "stop", TRADE_DATE, 10, alpaca_order_id="saved-stop")
    mock_alpaca.get_order.return_value = _broker_buy(id="ABC")
    mock_alpaca.get_order_by_client_id.return_value = {
        "id": "other-stop" if status == "mismatch" else "saved-stop",
        "client_order_id": stop_id,
        "status": "new" if status == "mismatch" else status,
        "side": "sell",
        "type": "stop",
        "symbol": "ABC",
        "qty": "10",
        "stop_price": "90.00",
        "filled_qty": "10" if status == "filled" else "0",
    }
    with patch("live.executor.time.sleep"):
        result = execute_poll_phase(config, db, mock_alpaca, TRADE_DATE, "restart")
    mock_alpaca.place_order.assert_not_called()
    if status == "new":
        assert result["stops_placed"] == 1
        assert db.get_open_positions()[0]["stop_order_id"] == "saved-stop"
        alert.assert_not_called()
    else:
        assert result["unprotected"] == 1
        assert db.is_kill_switch_on()
        assert db.get_pending_orders(TRADE_DATE, "entry")
        alert.assert_called_once()


def test_rollover_cannot_protect_same_balance_twice(config, db, mock_alpaca, alert):
    for day in ("2026-02-16", TRADE_DATE):
        db.add_order(
            f"{day}_ABC_entry_buy",
            "ABC",
            "buy",
            "entry",
            day,
            10,
            alpaca_order_id=day,
            planned_stop_price=90,
        )
    pending_buy(db, "DEF")
    mock_alpaca.get_positions.return_value = [
        {"symbol": s, "qty": "10", "side": "long"} for s in ("ABC", "DEF")
    ]
    mock_alpaca.get_order.return_value = fill()
    mock_alpaca.place_order.return_value = {"id": "stop-def"}
    with patch("live.executor.time.sleep"):
        result = execute_poll_phase(config, db, mock_alpaca, "2026-02-18", "next")
    assert db.is_kill_switch_on()
    assert result["unprotected"] == 2
    mock_alpaca.place_order.assert_called_once()
    assert mock_alpaca.place_order.call_args.kwargs["symbol"] == "DEF"
    assert [p["ticker"] for p in db.get_open_positions()] == ["DEF"]


@pytest.mark.parametrize("observed", [None, "0", "3", "11", "5.5"])
@pytest.mark.parametrize("restart", [True, False])
def test_cannot_lose_partial_buy_at_cancellation(config, db, mock_alpaca, alert, observed, restart):
    pending_buy(db, "ABC")
    row = db.get_pending_orders(TRADE_DATE)[0]
    terminal = {"status": "canceled", "filled_avg_price": "100.00"}
    if observed is not None:
        terminal["filled_qty"] = observed
    if restart:
        db.update_order_status(row["order_id"], "partially_filled", filled_qty=5)
        mock_alpaca.get_order.return_value = terminal
    else:
        mock_alpaca.get_order.side_effect = [fill("partially_filled", 5), terminal]
    with patch("live.executor.time.sleep"):
        execute_poll_phase(config, db, mock_alpaca, TRADE_DATE, "check", poll_timeout=10)
    mock_alpaca.place_order.assert_not_called()
    assert db.is_kill_switch_on()
    assert db.get_pending_orders(TRADE_DATE, "entry")[0]["filled_qty"] == 5
    alert.assert_called_once()


@pytest.mark.parametrize("mode", ["recovered", "resume", "halted"])
def test_same_day_recovery_refuses_to_oversell_reduced_holding(
    config, db, mock_alpaca, alert, mode
):
    mock_alpaca.get_positions.return_value = [{"symbol": "ABC", "qty": "5", "side": "long"}]
    with patch("live.executor.time.sleep"):
        if mode == "recovered":
            mock_alpaca.get_order_by_client_id.return_value = _broker_buy()
            execute_signals(
                config, db, mock_alpaca, _make_signals(entries=[_entry()]), TRADE_DATE, RUN_ID
            )
        else:
            pending_buy(db, "ABC")
            if mode == "resume":
                row = db.get_pending_orders(TRADE_DATE)[0]
                db.update_order_status(row["order_id"], "protection_pending", filled_qty=10)
            else:
                db.set_kill_switch(True)
            mock_alpaca.get_order.return_value = _broker_buy(id="ABC")
            execute_poll_phase(config, db, mock_alpaca, TRADE_DATE, "resume")
    mock_alpaca.place_order.assert_not_called()
    assert db.get_pending_orders(TRADE_DATE, "entry")
    assert not db.get_open_positions()
    assert db.is_kill_switch_on()
    alert.assert_called_once()


@pytest.mark.parametrize("broker_id", [None, "old-buy"])
def test_unresolved_prior_buy_blocks_fresh_client_id(config, db, mock_alpaca, alert, broker_id):
    """A crash can leave no holdings visible and the kill switch still off."""
    prior = "2026-02-16_ABC_entry_buy"
    db.add_order(
        prior,
        "ABC",
        "buy",
        "entry",
        "2026-02-16",
        10,
        alpaca_order_id=broker_id,
        planned_stop_price=90,
    )
    counts = execute_signals(
        config,
        db,
        mock_alpaca,
        _make_signals(entries=[_entry()]),
        TRADE_DATE,
        RUN_ID,
        skip_poll=True,
    )
    mock_alpaca.place_order.assert_not_called()
    assert counts["skipped"] == 1
    assert db.is_kill_switch_on()
    alert.assert_called_once()
    assert db.get_order_by_client_id(f"{TRADE_DATE}_ABC_entry_buy") is None
    assert db.get_order_by_client_id(prior)["alpaca_order_id"] == broker_id

    # The old order can still be reconciled and protected under the halt.
    recovered = _broker_buy(id="old-buy", client_order_id=prior)
    mock_alpaca.get_order_by_client_id.return_value = recovered
    mock_alpaca.get_order.return_value = recovered
    mock_alpaca.get_positions.return_value = [{"symbol": "ABC", "qty": "10", "side": "long"}]
    mock_alpaca.place_order.return_value = {"id": "old-stop"}
    with patch("live.executor.time.sleep"):
        polled = execute_poll_phase(config, db, mock_alpaca, TRADE_DATE, "recover")
    assert polled["stops_placed"] == 1
    mock_alpaca.place_order.assert_called_once()
    assert mock_alpaca.place_order.call_args.kwargs["client_order_id"] == "2026-02-16_ABC_stop_sell"


def test_pending_rotation_candidate_keeps_old_stop(config, db, mock_alpaca, exit_signal, alert):
    db.add_order(
        "2026-02-16_XYZ_entry_buy", "XYZ", "buy", "entry", "2026-02-16", 10, planned_stop_price=90
    )
    exit_signal["exits"][0]["reason"] = "rotated_out"
    mock_alpaca.get_order.return_value = fill("canceled", 0)
    with patch("live.executor.time.sleep"):
        execute_signals(config, db, mock_alpaca, exit_signal, TRADE_DATE, RUN_ID, skip_poll=True)
    mock_alpaca.cancel_order.assert_not_called()
    mock_alpaca.place_order.assert_not_called()
    assert db.get_open_positions()[0]["stop_order_id"] == "old"
    alert.assert_called_once()


def test_resolved_prior_buy_allows_new_entry(config, db, mock_alpaca, alert):
    old = db.add_order(
        "2026-02-16_ABC_entry_buy",
        "ABC",
        "buy",
        "entry",
        "2026-02-16",
        10,
        alpaca_order_id="old-buy",
        planned_stop_price=90,
    )
    db.update_order_status(old, "canceled", filled_qty=0)
    mock_alpaca.place_order.return_value = {"id": "new-buy"}
    execute_signals(
        config,
        db,
        mock_alpaca,
        _make_signals(entries=[_entry()]),
        TRADE_DATE,
        RUN_ID,
        skip_poll=True,
    )
    mock_alpaca.place_order.assert_called_once()
    assert (
        mock_alpaca.place_order.call_args.kwargs["client_order_id"] == f"{TRADE_DATE}_ABC_entry_buy"
    )
    alert.assert_not_called()
