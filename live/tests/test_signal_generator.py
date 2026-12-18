#!/usr/bin/env python3
"""Tests for live.signal_generator with mocked dependencies."""

import json
import logging
import os
import tempfile
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest

from backtest.html_parser import TradeCandidate
from backtest.price_fetcher import PriceBar
from backtest.tests.fake_price_fetcher import FakePriceFetcher
from backtest.trade_simulator import SkippedTrade
from live.config import LiveConfig
from live.signal_generator import (
    KillSwitchError,
    PriceValidationError,
    ReconciliationError,
    _configure_logging,
    _derive_json_path,
    _filter_candidates,
    _recover_untracked_positions,
    _skipped_trades_to_dicts,
    _strict_parse_json,
    _sync_positions_from_alpaca,
    generate_signals,
)
from live.state_db import StateDB

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_bar(date, open_p, high, low, close, volume=1000):
    return PriceBar(
        date=date,
        open=open_p,
        high=high,
        low=low,
        close=close,
        adj_close=close,
        volume=volume,
    )


def _build_weekly_bars(weeks):
    """Build daily bars spanning multiple weeks (Mon-Fri each)."""
    bars = []
    for week_start_str, close_p in weeks:
        dt = datetime.strptime(week_start_str, "%Y-%m-%d")
        for day_offset in range(5):
            d = (dt + timedelta(days=day_offset)).strftime("%Y-%m-%d")
            if day_offset == 4:
                bars.append(_make_bar(d, close_p - 1, close_p + 2, close_p - 3, close_p))
            else:
                bars.append(_make_bar(d, close_p, close_p + 2, close_p - 3, close_p + 0.5))
    return bars


def _make_candidate(
    ticker, score=80.0, grade="B", price=100.0, report_date="2026-02-14", company_name=None
):
    return TradeCandidate(
        ticker=ticker,
        report_date=report_date,
        grade=grade,
        grade_source="html",
        score=score,
        price=price,
        gap_size=5.0,
        company_name=company_name or f"{ticker} Inc.",
    )


_ALPACA_SPEC_SET = [
    "get_account",
    "get_positions",
    "get_clock",
    "get_order",
    "get_order_by_client_id",
    "list_orders",
    "place_order",
    "place_bracket_order",
    "cancel_order",
]


def _mock_alpaca_client(positions=None, clock_date="2026-02-17"):
    """Create a mock AlpacaClient."""
    client = MagicMock(spec_set=_ALPACA_SPEC_SET)
    client.get_positions.return_value = positions or []
    client.get_clock.return_value = {
        "timestamp": f"{clock_date}T09:30:00-05:00",
        "is_open": True,
    }
    return client


def _write_fake_report(
    tmp_dir,
    report_date="2026-02-14",
    candidates=None,
    *,
    write_json=True,
    json_override=None,
):
    """Write a minimal HTML report and matching JSON candidates file.

    Each candidate is a 4- or 5-tuple:
        (ticker, score, grade, price) -> gap_size defaults to 5.0
        (ticker, score, grade, price, gap_size)

    HTML is retained for backward compatibility with existing tests; the
    runtime path now reads the JSON exclusively.

    write_json=False: skip JSON generation (simulates JSON-missing scenario).
    json_override: dict written verbatim as JSON (for schema-violation tests).
    """
    if candidates is None:
        candidates = [("CRDO", 92, "A", 80.0), ("PLTR", 78, "B", 35.0)]

    cards = []
    for c in candidates:
        if len(c) == 5:
            ticker, score, grade, price, gap_size = c
        else:
            ticker, score, grade, price = c
            gap_size = 5.0
        cards.append(f"""
        <div class="stock-card {grade.lower()}-grade">
            <div class="stock-ticker"><span class="ticker-symbol">${ticker}</span></div>
            <div class="stock-company">{ticker} Inc.</div>
            <div class="score-value">{score}/100</div>
            <div class="stock-grade grade-{grade.lower()}">{grade}</div>
            <div class="metric-box">
                <div class="metric-label">Price</div>
                <div class="metric-value">${price}</div>
            </div>
            <div class="metric-box">
                <div class="metric-label">Gap Up</div>
                <div class="metric-value">{gap_size}%</div>
            </div>
        </div>
        """)

    html = f"""<html><body>
    <section class="grade-section">
        {"".join(cards)}
    </section>
    </body></html>"""

    filename = f"earnings_trade_analysis_{report_date}.html"
    filepath = os.path.join(tmp_dir, filename)
    with open(filepath, "w") as f:
        f.write(html)

    if write_json:
        json_filename = f"earnings_trade_candidates_{report_date}.json"
        json_filepath = os.path.join(tmp_dir, json_filename)
        if json_override is not None:
            payload = json_override
        else:
            json_candidates = []
            for c in candidates:
                if len(c) == 5:
                    ticker, score, grade, price, gap_size = c
                else:
                    ticker, score, grade, price = c
                    gap_size = 5.0
                json_candidates.append(
                    {
                        "ticker": ticker,
                        "grade": grade,
                        "score": float(score),
                        "price": float(price),
                        "gap_size": float(gap_size),
                        "company_name": f"{ticker} Inc.",
                    }
                )
            payload = {
                "report_date": report_date,
                "generated_at": f"{report_date}T06:00:00-05:00",
                "candidates": json_candidates,
            }
        with open(json_filepath, "w") as f:
            json.dump(payload, f)

    return filepath


def _add_db_position(
    db,
    ticker,
    position_id=None,
    entry_price=150.0,
    shares=66,
    score=70.0,
    grade="B",
    entry_date="2026-02-10",
):
    """Add a position to DB and return position_id."""
    return db.add_position(
        ticker=ticker,
        entry_date=entry_date,
        entry_price=entry_price,
        target_shares=shares,
        actual_shares=shares,
        invested=entry_price * shares,
        stop_price=entry_price * 0.9,
        stop_order_id=f"stop-{ticker}",
        score=score,
        grade=grade,
        grade_source="html",
        report_date="2026-02-07",
        company_name=f"{ticker} Inc.",
        gap_size=3.0,
    )


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def db():
    return StateDB(":memory:")


@pytest.fixture
def config():
    return LiveConfig(max_positions=3, daily_entry_limit=10)


@pytest.fixture
def price_fetcher():
    """Price fetcher with uptrending bars (no trailing stop trigger)."""
    bars = _build_weekly_bars(
        [
            ("2025-09-08", 100),
            ("2025-09-15", 105),
            ("2025-09-22", 110),
            ("2025-09-29", 115),
            ("2025-10-06", 120),
            ("2025-10-13", 125),
            ("2025-10-20", 130),
            ("2025-10-27", 135),
            ("2025-11-03", 140),
            ("2025-11-10", 145),
            ("2025-11-17", 150),
            ("2025-11-24", 155),
            ("2025-12-01", 160),
            ("2025-12-08", 165),
            ("2025-12-15", 170),
            ("2025-12-22", 175),
            ("2026-01-05", 180),
            ("2026-01-12", 185),
            ("2026-01-19", 190),
            ("2026-01-26", 195),
            ("2026-02-02", 200),
            ("2026-02-09", 205),
            ("2026-02-16", 210),
        ]
    )
    return FakePriceFetcher({"DEFAULT": bars})


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestKillSwitch:
    def test_kill_switch_blocks(self, db, config, price_fetcher):
        """Kill switch ON should raise KillSwitchError."""
        db.set_kill_switch(True)
        with tempfile.TemporaryDirectory() as tmp_dir:
            report = _write_fake_report(tmp_dir)
            with pytest.raises(KillSwitchError):
                generate_signals(
                    config=config,
                    state_db=db,
                    alpaca_client=None,
                    price_fetcher=price_fetcher,
                    report_file=report,
                    output_dir=os.path.join(tmp_dir, "signals"),
                    trade_date="2026-02-17",
                    run_id="test-kill",
                )


class TestReconciliation:
    def test_db_alpaca_mismatch_fails(self, db, config, price_fetcher):
        """Position mismatch without --force should exit code 4."""
        _add_db_position(db, "AAPL")
        _add_db_position(db, "MSFT")
        # Alpaca only has AAPL
        mock_alpaca = _mock_alpaca_client(
            positions=[{"symbol": "AAPL", "unrealized_pl": "10.0", "qty": "66"}]
        )
        mock_alpaca.get_order.side_effect = Exception("order not found")
        with tempfile.TemporaryDirectory() as tmp_dir:
            report = _write_fake_report(tmp_dir)
            with pytest.raises(ReconciliationError):
                generate_signals(
                    config=config,
                    state_db=db,
                    alpaca_client=mock_alpaca,
                    price_fetcher=price_fetcher,
                    report_file=report,
                    output_dir=os.path.join(tmp_dir, "signals"),
                    trade_date="2026-02-17",
                    run_id="test-mismatch",
                )

    def test_db_alpaca_mismatch_force(self, db, config, price_fetcher):
        """Position mismatch with --force should continue."""
        _add_db_position(db, "AAPL")
        _add_db_position(db, "MSFT")
        mock_alpaca = _mock_alpaca_client(
            positions=[{"symbol": "AAPL", "unrealized_pl": "10.0", "qty": "66"}]
        )
        mock_alpaca.get_order.side_effect = Exception("order not found")
        with tempfile.TemporaryDirectory() as tmp_dir:
            report = _write_fake_report(tmp_dir)
            result = generate_signals(
                config=config,
                state_db=db,
                alpaca_client=mock_alpaca,
                price_fetcher=price_fetcher,
                report_file=report,
                output_dir=os.path.join(tmp_dir, "signals"),
                trade_date="2026-02-17",
                run_id="test-force",
                force=True,
            )
            assert "execution" in result
            assert "shadow" in result


class TestTrailingStopExits:
    def test_generates_exit_on_trend_break(self, db):
        """Trailing stop trigger should produce an exit signal."""
        # Use EMA period 3 (smaller) to reduce warmup requirements
        config = LiveConfig(max_positions=3, primary_trailing_period=3, daily_entry_limit=10)
        _add_db_position(db, "FAIL", entry_date="2025-09-29", entry_price=115.0)

        # Build enough bars for EMA-3 warmup + transition (2 weeks) + drop
        bars = _build_weekly_bars(
            [
                ("2025-09-08", 100),  # EMA warmup 1
                ("2025-09-15", 105),  # EMA warmup 2
                ("2025-09-22", 110),  # EMA warmup 3 (SMA seed ready)
                ("2025-09-29", 115),  # Entry week
                ("2025-10-06", 120),  # Post-entry week 1
                ("2025-10-13", 125),  # Post-entry week 2 (transition met)
                ("2025-10-20", 80),  # Sharp drop below EMA -> trend break
            ]
        )
        fetcher = FakePriceFetcher({"FAIL": bars})

        with tempfile.TemporaryDirectory() as tmp_dir:
            report = _write_fake_report(tmp_dir, candidates=[("NEWCO", 90, "A", 50.0)])
            result = generate_signals(
                config=config,
                state_db=db,
                alpaca_client=None,
                price_fetcher=fetcher,
                report_file=report,
                output_dir=os.path.join(tmp_dir, "signals"),
                trade_date="2025-10-24",
                run_id="test-exit",
            )

        ema = result["execution"]
        exit_tickers = [e["ticker"] for e in ema["exits"]]
        assert "FAIL" in exit_tickers
        assert ema["exits"][0]["reason"] == "trend_break"


class TestRotation:
    def test_rotation_logic(self, db):
        """Rotation should replace weakest position with better candidate."""
        config = LiveConfig(max_positions=2, daily_entry_limit=10)

        # Fill to max positions
        _add_db_position(db, "WEAK", score=50.0, entry_price=100.0)
        _add_db_position(db, "STRONG", score=90.0, entry_price=100.0)

        # Alpaca positions with WEAK having negative P&L
        mock_alpaca = _mock_alpaca_client(
            positions=[
                {"symbol": "WEAK", "unrealized_pl": "-500.0", "qty": "66"},
                {"symbol": "STRONG", "unrealized_pl": "200.0", "qty": "66"},
            ]
        )

        # Uptrending bars (no trailing stop trigger)
        bars = _build_weekly_bars(
            [
                ("2025-09-08", 100),
                ("2025-09-15", 105),
                ("2025-09-22", 110),
                ("2025-09-29", 115),
                ("2025-10-06", 120),
                ("2025-10-13", 125),
                ("2025-10-20", 130),
                ("2025-10-27", 135),
                ("2025-11-03", 140),
                ("2025-11-10", 145),
                ("2025-11-17", 150),
                ("2025-11-24", 155),
                ("2025-12-01", 160),
                ("2025-12-08", 165),
                ("2025-12-15", 170),
                ("2025-12-22", 175),
                ("2026-01-05", 180),
                ("2026-01-12", 185),
                ("2026-01-19", 190),
                ("2026-01-26", 195),
                ("2026-02-02", 200),
                ("2026-02-09", 205),
                ("2026-02-16", 210),
            ]
        )
        fetcher = FakePriceFetcher({"WEAK": bars, "STRONG": bars})

        with tempfile.TemporaryDirectory() as tmp_dir:
            # New candidate with higher score than WEAK
            report = _write_fake_report(
                tmp_dir,
                candidates=[("BETTER", 95, "A", 80.0)],
            )
            result = generate_signals(
                config=config,
                state_db=db,
                alpaca_client=mock_alpaca,
                price_fetcher=fetcher,
                report_file=report,
                output_dir=os.path.join(tmp_dir, "signals"),
                trade_date="2026-02-17",
                run_id="test-rotation",
            )

        ema = result["execution"]
        exit_tickers = [e["ticker"] for e in ema["exits"]]
        entry_tickers = [e["ticker"] for e in ema["entries"]]
        assert "WEAK" in exit_tickers
        assert "BETTER" in entry_tickers
        assert ema["entries"][0]["report_price"] == 80.0
        # Check rotation reason
        weak_exit = next(e for e in ema["exits"] if e["ticker"] == "WEAK")
        assert weak_exit["reason"] == "rotated_out"


class TestNewEntries:
    def test_new_entries_within_capacity(self, db, config, price_fetcher):
        """Should add entries up to max_positions."""
        # config.max_positions = 3, no existing positions
        with tempfile.TemporaryDirectory() as tmp_dir:
            report = _write_fake_report(
                tmp_dir,
                candidates=[
                    ("AAA", 95, "A", 100.0),
                    ("BBB", 85, "A", 50.0),
                    ("CCC", 75, "B", 200.0),
                    ("DDD", 65, "C", 30.0),  # Should be skipped (capacity)
                ],
            )
            result = generate_signals(
                config=config,
                state_db=db,
                alpaca_client=None,
                price_fetcher=price_fetcher,
                report_file=report,
                output_dir=os.path.join(tmp_dir, "signals"),
                trade_date="2026-02-17",
                run_id="test-entries",
            )

        ema = result["execution"]
        assert len(ema["entries"]) == 3
        entry_tickers = [e["ticker"] for e in ema["entries"]]
        assert "AAA" in entry_tickers
        assert "BBB" in entry_tickers
        assert "CCC" in entry_tickers
        # DDD skipped due to capacity
        skipped_tickers = [s["ticker"] for s in ema["skipped"]]
        assert "DDD" in skipped_tickers

    def test_duplicate_ticker_skipped(self, db, config, price_fetcher):
        """Already-held tickers should be skipped."""
        _add_db_position(db, "CRDO")  # Already held

        with tempfile.TemporaryDirectory() as tmp_dir:
            report = _write_fake_report(
                tmp_dir,
                candidates=[("CRDO", 92, "A", 80.0), ("PLTR", 78, "B", 35.0)],
            )
            result = generate_signals(
                config=config,
                state_db=db,
                alpaca_client=None,
                price_fetcher=price_fetcher,
                report_file=report,
                output_dir=os.path.join(tmp_dir, "signals"),
                trade_date="2026-02-17",
                run_id="test-dup",
            )

        ema = result["execution"]
        entry_tickers = [e["ticker"] for e in ema["entries"]]
        assert "CRDO" not in entry_tickers
        assert "PLTR" in entry_tickers
        skipped_tickers = [s["ticker"] for s in ema["skipped"]]
        assert "CRDO" in skipped_tickers


class TestShadow:
    def test_shadow_independent_calculation(self, db, config, price_fetcher):
        """Shadow path should use shadow_positions, not real positions."""
        # Real position: AAPL
        _add_db_position(db, "AAPL")
        # Shadow position: NVDA
        db.add_shadow_position(
            strategy="nwl_p4",
            ticker="NVDA",
            entry_date="2026-02-10",
            entry_price=300.0,
            shares=33,
            invested=9900.0,
            stop_price=270.0,
            report_date="2026-02-07",
            score=85.0,
            grade="A",
        )

        with tempfile.TemporaryDirectory() as tmp_dir:
            report = _write_fake_report(
                tmp_dir,
                candidates=[("CRDO", 92, "A", 80.0)],
            )
            result = generate_signals(
                config=config,
                state_db=db,
                alpaca_client=None,
                price_fetcher=price_fetcher,
                report_file=report,
                output_dir=os.path.join(tmp_dir, "signals"),
                trade_date="2026-02-17",
                run_id="test-shadow",
            )

        nwl = result["shadow"]
        # Shadow should know about NVDA (shadow pos), not AAPL (real pos)
        assert nwl["summary"]["open_positions_before"] == 1
        # CRDO should be entered in shadow (capacity = 3 - 1 = 2 slots)
        entry_tickers = [e["ticker"] for e in nwl["entries"]]
        assert "CRDO" in entry_tickers


class TestSignalFormat:
    def test_signal_json_format(self, db, config, price_fetcher):
        """Output JSON should have all required fields."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            report = _write_fake_report(tmp_dir)
            result = generate_signals(
                config=config,
                state_db=db,
                alpaca_client=None,
                price_fetcher=price_fetcher,
                report_file=report,
                output_dir=os.path.join(tmp_dir, "signals"),
                trade_date="2026-02-17",
                run_id="test-format",
            )

            for key in ("execution", "shadow"):
                sig = result[key]
                assert "trade_date" in sig
                assert "strategy" in sig
                assert "run_id" in sig
                assert "generated_at" in sig
                assert "exits" in sig
                assert "entries" in sig
                assert "skipped" in sig
                assert "summary" in sig

                summary = sig["summary"]
                assert "total_exits" in summary
                assert "total_entries" in summary
                assert "total_skipped" in summary
                assert "open_positions_before" in summary
                assert "open_positions_after" in summary
                assert "daily_entry_limit" in summary

            # Verify JSON file was written
            execution_file = os.path.join(
                tmp_dir, "signals", "trade_signals_2026-02-17_nwl_p4.json"
            )
            assert os.path.exists(execution_file)
            with open(execution_file) as f:
                loaded = json.load(f)
            assert loaded["strategy"] == "nwl_p4"
            assert loaded["signal_role"] == "execution"

            # Verify entry structure
            for entry in result["execution"]["entries"]:
                assert "ticker" in entry
                assert "side" in entry
                assert "qty" in entry
                assert "score" in entry
                assert "grade" in entry
                assert "stop_price" in entry


class TestDryRun:
    def test_dry_run_no_db_write(self, db, config, price_fetcher):
        """Dry run should not write shadow positions to DB."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            report = _write_fake_report(
                tmp_dir,
                candidates=[("CRDO", 92, "A", 80.0)],
            )
            result = generate_signals(
                config=config,
                state_db=db,
                alpaca_client=None,
                price_fetcher=price_fetcher,
                report_file=report,
                output_dir=os.path.join(tmp_dir, "signals"),
                trade_date="2026-02-17",
                run_id="test-dry",
                dry_run=True,
            )

        # Shadow entries generated but NOT written to DB
        nwl = result["shadow"]
        assert len(nwl["entries"]) > 0

        # DB should have no shadow positions
        shadow = db.get_shadow_positions("nwl_p4")
        assert len(shadow) == 0

        # DB should have no shadow signals record
        with db._connect() as conn:
            row = conn.execute("SELECT COUNT(*) as cnt FROM shadow_signals").fetchone()
            assert row["cnt"] == 0


class TestFilterCandidates:
    def test_filter_by_grade(self):
        """Filter should respect min_grade."""
        candidates = [
            _make_candidate("A1", score=90, grade="A"),
            _make_candidate("B1", score=75, grade="B"),
            _make_candidate("C1", score=60, grade="C"),
            _make_candidate("D1", score=45, grade="D"),
        ]
        # min_grade B -> only A and B
        result = _filter_candidates(candidates, "B")
        tickers = [c.ticker for c in result]
        assert "A1" in tickers
        assert "B1" in tickers
        assert "C1" not in tickers
        assert "D1" not in tickers

    def test_filter_sorts_by_score_desc(self):
        """Filtered candidates should be sorted by score descending."""
        candidates = [
            _make_candidate("LOW", score=60, grade="B"),
            _make_candidate("HIGH", score=95, grade="A"),
            _make_candidate("MID", score=80, grade="B"),
        ]
        result = _filter_candidates(candidates, "D")
        assert result[0].ticker == "HIGH"
        assert result[1].ticker == "MID"
        assert result[2].ticker == "LOW"


class TestSkippedTradesToDicts:
    """Unit tests for the shared SkippedTrade -> skipped dict converter."""

    def test_none_returns_empty_list(self):
        assert _skipped_trades_to_dicts(None) == []

    def test_empty_list_returns_empty_list(self):
        assert _skipped_trades_to_dicts([]) == []

    def test_single_item_preserves_fields(self):
        s = SkippedTrade(
            ticker="PLBY",
            report_date="2026-02-17",
            grade="B",
            score=71.0,
            skip_reason="filter_low_price_0_30",
        )
        assert _skipped_trades_to_dicts([s]) == [
            {"ticker": "PLBY", "reason": "filter_low_price_0_30", "score": 71.0},
        ]

    def test_score_none_coerces_to_zero(self):
        s = SkippedTrade(
            ticker="X", report_date="2026-02-17", grade="C", score=None, skip_reason="r"
        )
        result = _skipped_trades_to_dicts([s])
        assert result[0]["score"] == 0

    def test_multiple_items_preserve_order(self):
        items = [
            SkippedTrade(ticker=t, report_date="2026-02-17", grade="B", score=50.0, skip_reason="r")
            for t in ("A", "B", "C")
        ]
        tickers = [d["ticker"] for d in _skipped_trades_to_dicts(items)]
        assert tickers == ["A", "B", "C"]


class TestEntryQualityFilter:
    """Entry quality filter integration in generate_signals.

    The filter is manifest-controlled. Canonical live defaults keep it off;
    explicit config enables the historical live safety profile used by these
    regression tests.
    """

    @staticmethod
    def _filter_config(**overrides):
        values = {
            "max_positions": 10,
            "daily_entry_limit": 5,
            "entry_quality_filter": True,
            "exclude_price_min": 0,
            "exclude_price_max": 30,
            "risk_gap_threshold": 10,
            "risk_score_threshold": 85,
        }
        values.update(overrides)
        return LiveConfig(**values)

    def test_default_config_does_not_apply_live_only_filter(self, db, price_fetcher):
        """Default config follows reports/backtest/run_manifest.json: no entry filter."""
        config = LiveConfig(max_positions=10, daily_entry_limit=5)
        with tempfile.TemporaryDirectory() as tmp_dir:
            report = _write_fake_report(
                tmp_dir,
                candidates=[("PLBY", 71, "B", 1.87), ("SAFE", 70, "B", 50.0)],
            )
            result = generate_signals(
                config=config,
                state_db=db,
                alpaca_client=None,
                price_fetcher=price_fetcher,
                report_file=report,
                output_dir=os.path.join(tmp_dir, "signals"),
                trade_date="2026-02-17",
                run_id="test-filter-off",
            )
        entry_tickers = [e["ticker"] for e in result["execution"]["entries"]]
        assert "PLBY" in entry_tickers
        assert "SAFE" in entry_tickers

    def test_penny_stock_excluded(self, db, price_fetcher):
        """PLBY-style $1.87 penny stock must be excluded."""
        config = self._filter_config()
        with tempfile.TemporaryDirectory() as tmp_dir:
            report = _write_fake_report(
                tmp_dir,
                candidates=[
                    ("PLBY", 71, "B", 1.87),
                    ("SAFE", 70, "B", 50.0),
                ],
            )
            result = generate_signals(
                config=config,
                state_db=db,
                alpaca_client=None,
                price_fetcher=price_fetcher,
                report_file=report,
                output_dir=os.path.join(tmp_dir, "signals"),
                trade_date="2026-02-17",
                run_id="test-penny",
            )
        ema = result["execution"]
        entry_tickers = [e["ticker"] for e in ema["entries"]]
        assert "PLBY" not in entry_tickers
        assert "SAFE" in entry_tickers
        skipped_reasons = {s["ticker"]: s["reason"] for s in ema["skipped"]}
        assert "PLBY" in skipped_reasons
        assert "low_price" in skipped_reasons["PLBY"]

    def test_price_boundary_9_99_excluded(self, db, price_fetcher):
        """$9.99 below $30 ceiling -> excluded."""
        config = self._filter_config()
        with tempfile.TemporaryDirectory() as tmp_dir:
            report = _write_fake_report(
                tmp_dir,
                candidates=[("LOW", 80, "B", 9.99), ("PASS", 75, "B", 50.0)],
            )
            result = generate_signals(
                config=config,
                state_db=db,
                alpaca_client=None,
                price_fetcher=price_fetcher,
                report_file=report,
                output_dir=os.path.join(tmp_dir, "signals"),
                trade_date="2026-02-17",
                run_id="test-999",
            )
        entry_tickers = [e["ticker"] for e in result["execution"]["entries"]]
        assert "LOW" not in entry_tickers
        assert "PASS" in entry_tickers

    def test_price_boundary_29_99_excluded(self, db, price_fetcher):
        """$29.99 still inside [0,30) -> excluded."""
        config = self._filter_config()
        with tempfile.TemporaryDirectory() as tmp_dir:
            report = _write_fake_report(
                tmp_dir,
                candidates=[("EDGE", 80, "B", 29.99), ("PASS", 75, "B", 50.0)],
            )
            result = generate_signals(
                config=config,
                state_db=db,
                alpaca_client=None,
                price_fetcher=price_fetcher,
                report_file=report,
                output_dir=os.path.join(tmp_dir, "signals"),
                trade_date="2026-02-17",
                run_id="test-2999",
            )
        entry_tickers = [e["ticker"] for e in result["execution"]["entries"]]
        assert "EDGE" not in entry_tickers
        assert "PASS" in entry_tickers

    def test_price_boundary_30_not_excluded(self, db, price_fetcher):
        """$30.00 exactly -> passes (range is exclusive on upper bound).

        Asserts the candidate makes it all the way to a placed entry with
        qty > 0 and does NOT appear in skipped with a filter reason.
        This distinguishes "filter with correct boundary" from "no filter
        at all" which would also let $30 pass.
        """
        config = self._filter_config()
        with tempfile.TemporaryDirectory() as tmp_dir:
            report = _write_fake_report(
                tmp_dir,
                candidates=[("EXACT", 80, "B", 30.0)],
            )
            result = generate_signals(
                config=config,
                state_db=db,
                alpaca_client=None,
                price_fetcher=price_fetcher,
                report_file=report,
                output_dir=os.path.join(tmp_dir, "signals"),
                trade_date="2026-02-17",
                run_id="test-30",
            )
        ema = result["execution"]
        entries = [e for e in ema["entries"] if e["ticker"] == "EXACT"]
        assert len(entries) == 1
        assert entries[0]["qty"] > 0
        assert entries[0]["report_price"] > 0
        filter_reasons = {s["reason"] for s in ema["skipped"] if s["ticker"] == "EXACT"}
        assert not any("low_price" in r or "high_gap_score" in r for r in filter_reasons)

    def test_gap_score_combo_excluded(self, db, price_fetcher):
        """gap>=10 & score>=85 combo excluded even with safe price."""
        config = self._filter_config()
        with tempfile.TemporaryDirectory() as tmp_dir:
            report = _write_fake_report(
                tmp_dir,
                candidates=[
                    # (ticker, score, grade, price, gap_size)
                    ("RISKY", 90, "A", 100.0, 12.0),  # gap=12 & score=90 -> excluded
                    ("SAFE", 75, "B", 100.0, 5.0),
                ],
            )
            result = generate_signals(
                config=config,
                state_db=db,
                alpaca_client=None,
                price_fetcher=price_fetcher,
                report_file=report,
                output_dir=os.path.join(tmp_dir, "signals"),
                trade_date="2026-02-17",
                run_id="test-combo",
            )
        ema = result["execution"]
        entry_tickers = [e["ticker"] for e in ema["entries"]]
        assert "RISKY" not in entry_tickers
        assert "SAFE" in entry_tickers
        skipped_reasons = {s["ticker"]: s["reason"] for s in ema["skipped"]}
        assert "RISKY" in skipped_reasons
        assert "high_gap_score" in skipped_reasons["RISKY"]

    def test_shadow_also_filtered(self, db, price_fetcher):
        """Shadow path must record filter rejections in its own skipped list.

        Asserts the pre_skipped wiring for shadow is live: if this wire
        is removed, PLBY is still filtered from candidates so entries
        would look fine, but shadow_skipped would lose the audit trail
        which this assertion catches.
        """
        config = self._filter_config()
        with tempfile.TemporaryDirectory() as tmp_dir:
            report = _write_fake_report(
                tmp_dir,
                candidates=[("PLBY", 71, "B", 1.87), ("SAFE", 70, "B", 50.0)],
            )
            result = generate_signals(
                config=config,
                state_db=db,
                alpaca_client=None,
                price_fetcher=price_fetcher,
                report_file=report,
                output_dir=os.path.join(tmp_dir, "signals"),
                trade_date="2026-02-17",
                run_id="test-shadow-filter",
            )
        shadow = result["shadow"]
        shadow_entries = [e["ticker"] for e in shadow["entries"]]
        assert "PLBY" not in shadow_entries
        assert "SAFE" in shadow_entries
        shadow_skipped = {s["ticker"]: s["reason"] for s in shadow["skipped"]}
        assert "PLBY" in shadow_skipped
        assert "low_price" in shadow_skipped["PLBY"]

    def test_vix_filter_is_config_controlled(self, db):
        """VIX filter only applies when enabled by config/manifest."""
        config = LiveConfig(
            max_positions=10,
            daily_entry_limit=5,
            vix_filter=True,
            vix_threshold=20.0,
        )
        fetcher = FakePriceFetcher({"^VIX": [_make_bar("2026-02-14", 25.0, 26.0, 24.0, 25.5)]})
        with tempfile.TemporaryDirectory() as tmp_dir:
            report = _write_fake_report(
                tmp_dir,
                candidates=[("RISK", 80, "B", 100.0, 5.0), ("SAFE", 75, "B", 80.0, 5.0)],
            )
            result = generate_signals(
                config=config,
                state_db=db,
                alpaca_client=None,
                price_fetcher=fetcher,
                report_file=report,
                output_dir=os.path.join(tmp_dir, "signals"),
                trade_date="2026-02-17",
                run_id="test-vix-filter",
            )

        assert result["execution"]["entries"] == []
        assert {s["reason"] for s in result["execution"]["skipped"]} == {"filter_high_vix_20.0"}


class TestDailyEntryLimit:
    def test_daily_limit_caps_entries(self, db, price_fetcher):
        """daily_entry_limit=2, max_positions=10, 5 candidates -> 2 entries, 3 daily_limit skips."""
        config = LiveConfig(max_positions=10, daily_entry_limit=2)
        with tempfile.TemporaryDirectory() as tmp_dir:
            report = _write_fake_report(
                tmp_dir,
                candidates=[
                    ("AAA", 95, "A", 100.0),
                    ("BBB", 85, "A", 50.0),
                    ("CCC", 75, "B", 200.0),
                    ("DDD", 65, "C", 30.0),
                    ("EEE", 55, "C", 40.0),
                ],
            )
            result = generate_signals(
                config=config,
                state_db=db,
                alpaca_client=None,
                price_fetcher=price_fetcher,
                report_file=report,
                output_dir=os.path.join(tmp_dir, "signals"),
                trade_date="2026-02-17",
                run_id="test-daily-limit",
            )

        ema = result["execution"]
        assert len(ema["entries"]) == 2
        entry_tickers = [e["ticker"] for e in ema["entries"]]
        assert "AAA" in entry_tickers
        assert "BBB" in entry_tickers
        # Remaining 3 should be skipped with daily_limit reason
        daily_skips = [s for s in ema["skipped"] if s["reason"] == "daily_limit"]
        assert len(daily_skips) == 3

    def test_capacity_binds_before_daily_limit(self, db, price_fetcher):
        """max_positions=1, daily_entry_limit=5, 3 candidates -> 1 entry, 2 capacity_full skips."""
        config = LiveConfig(max_positions=1, daily_entry_limit=5)
        with tempfile.TemporaryDirectory() as tmp_dir:
            report = _write_fake_report(
                tmp_dir,
                candidates=[
                    ("AAA", 95, "A", 100.0),
                    ("BBB", 85, "A", 50.0),
                    ("CCC", 75, "B", 200.0),
                ],
            )
            result = generate_signals(
                config=config,
                state_db=db,
                alpaca_client=None,
                price_fetcher=price_fetcher,
                report_file=report,
                output_dir=os.path.join(tmp_dir, "signals"),
                trade_date="2026-02-17",
                run_id="test-cap-binds",
            )

        ema = result["execution"]
        assert len(ema["entries"]) == 1
        capacity_skips = [s for s in ema["skipped"] if s["reason"] == "capacity_full"]
        assert len(capacity_skips) == 2

    def test_rotation_counts_toward_daily_limit(self, db):
        """daily_entry_limit=1, rotation consumes it -> no additional entries."""
        config = LiveConfig(max_positions=2, daily_entry_limit=1)

        # Fill to max positions
        _add_db_position(db, "WEAK", score=50.0, entry_price=100.0)
        _add_db_position(db, "STRONG", score=90.0, entry_price=100.0)

        # Alpaca positions with WEAK having negative P&L
        mock_alpaca = _mock_alpaca_client(
            positions=[
                {"symbol": "WEAK", "unrealized_pl": "-500.0", "qty": "66"},
                {"symbol": "STRONG", "unrealized_pl": "200.0", "qty": "66"},
            ]
        )

        # Uptrending bars (no trailing stop trigger)
        bars = _build_weekly_bars(
            [
                ("2025-09-08", 100),
                ("2025-09-15", 105),
                ("2025-09-22", 110),
                ("2025-09-29", 115),
                ("2025-10-06", 120),
                ("2025-10-13", 125),
                ("2025-10-20", 130),
                ("2025-10-27", 135),
                ("2025-11-03", 140),
                ("2025-11-10", 145),
                ("2025-11-17", 150),
                ("2025-11-24", 155),
                ("2025-12-01", 160),
                ("2025-12-08", 165),
                ("2025-12-15", 170),
                ("2025-12-22", 175),
                ("2026-01-05", 180),
                ("2026-01-12", 185),
                ("2026-01-19", 190),
                ("2026-01-26", 195),
                ("2026-02-02", 200),
                ("2026-02-09", 205),
                ("2026-02-16", 210),
            ]
        )
        fetcher = FakePriceFetcher({"WEAK": bars, "STRONG": bars})

        with tempfile.TemporaryDirectory() as tmp_dir:
            # BETTER triggers rotation, EXTRA should be blocked by daily limit
            report = _write_fake_report(
                tmp_dir,
                candidates=[
                    ("BETTER", 95, "A", 80.0),
                    ("EXTRA", 70, "B", 60.0),
                ],
            )
            result = generate_signals(
                config=config,
                state_db=db,
                alpaca_client=mock_alpaca,
                price_fetcher=fetcher,
                report_file=report,
                output_dir=os.path.join(tmp_dir, "signals"),
                trade_date="2026-02-17",
                run_id="test-rotation-daily",
            )

        ema = result["execution"]
        # Rotation used the 1 daily slot: WEAK out, BETTER in
        entry_tickers = [e["ticker"] for e in ema["entries"]]
        assert "BETTER" in entry_tickers
        assert len(ema["entries"]) == 1
        # EXTRA should be skipped (both capacity and daily limit bind here)
        skipped_tickers = [s["ticker"] for s in ema["skipped"]]
        assert "EXTRA" in skipped_tickers

    def test_daily_limit_in_summary(self, db, price_fetcher):
        """summary should include daily_entry_limit."""
        config = LiveConfig(max_positions=3, daily_entry_limit=2)
        with tempfile.TemporaryDirectory() as tmp_dir:
            report = _write_fake_report(tmp_dir)
            result = generate_signals(
                config=config,
                state_db=db,
                alpaca_client=None,
                price_fetcher=price_fetcher,
                report_file=report,
                output_dir=os.path.join(tmp_dir, "signals"),
                trade_date="2026-02-17",
                run_id="test-summary",
            )

        assert result["execution"]["summary"]["daily_entry_limit"] == 2
        assert result["shadow"]["summary"]["daily_entry_limit"] == 2

    def test_shadow_daily_limit(self, db, price_fetcher):
        """Shadow path also enforces daily_entry_limit independently."""
        config = LiveConfig(max_positions=10, daily_entry_limit=1)
        with tempfile.TemporaryDirectory() as tmp_dir:
            report = _write_fake_report(
                tmp_dir,
                candidates=[
                    ("AAA", 95, "A", 100.0),
                    ("BBB", 85, "A", 50.0),
                ],
            )
            result = generate_signals(
                config=config,
                state_db=db,
                alpaca_client=None,
                price_fetcher=price_fetcher,
                report_file=report,
                output_dir=os.path.join(tmp_dir, "signals"),
                trade_date="2026-02-17",
                run_id="test-shadow-daily",
            )

        nwl = result["shadow"]
        assert len(nwl["entries"]) == 1
        daily_skips = [s for s in nwl["skipped"] if s["reason"] == "daily_limit"]
        assert len(daily_skips) == 1

    def test_rotation_does_not_exceed_max_positions(self, db):
        """After rotation, open_positions_after must not exceed max_positions."""
        config = LiveConfig(max_positions=2, daily_entry_limit=10)

        _add_db_position(db, "WEAK", score=50.0, entry_price=100.0)
        _add_db_position(db, "STRONG", score=90.0, entry_price=100.0)

        mock_alpaca = _mock_alpaca_client(
            positions=[
                {"symbol": "WEAK", "unrealized_pl": "-500.0", "qty": "66"},
                {"symbol": "STRONG", "unrealized_pl": "200.0", "qty": "66"},
            ]
        )

        bars = _build_weekly_bars(
            [
                ("2025-09-08", 100),
                ("2025-09-15", 105),
                ("2025-09-22", 110),
                ("2025-09-29", 115),
                ("2025-10-06", 120),
                ("2025-10-13", 125),
                ("2025-10-20", 130),
                ("2025-10-27", 135),
                ("2025-11-03", 140),
                ("2025-11-10", 145),
                ("2025-11-17", 150),
                ("2025-11-24", 155),
                ("2025-12-01", 160),
                ("2025-12-08", 165),
                ("2025-12-15", 170),
                ("2025-12-22", 175),
                ("2026-01-05", 180),
                ("2026-01-12", 185),
                ("2026-01-19", 190),
                ("2026-01-26", 195),
                ("2026-02-02", 200),
                ("2026-02-09", 205),
                ("2026-02-16", 210),
            ]
        )
        fetcher = FakePriceFetcher({"WEAK": bars, "STRONG": bars})

        with tempfile.TemporaryDirectory() as tmp_dir:
            # BETTER triggers rotation; EXTRA must NOT enter (capacity full)
            report = _write_fake_report(
                tmp_dir,
                candidates=[
                    ("BETTER", 95, "A", 80.0),
                    ("EXTRA", 70, "B", 60.0),
                ],
            )
            result = generate_signals(
                config=config,
                state_db=db,
                alpaca_client=mock_alpaca,
                price_fetcher=fetcher,
                report_file=report,
                output_dir=os.path.join(tmp_dir, "signals"),
                trade_date="2026-02-17",
                run_id="test-rotation-cap",
            )

        ema = result["execution"]
        assert ema["summary"]["open_positions_after"] <= config.max_positions
        entry_tickers = [e["ticker"] for e in ema["entries"]]
        assert "BETTER" in entry_tickers
        assert "EXTRA" not in entry_tickers
        cap_skips = [s for s in ema["skipped"] if s["reason"] == "capacity_full"]
        assert any(s["ticker"] == "EXTRA" for s in cap_skips)

    def test_negative_daily_limit_rejected(self):
        """daily_entry_limit < 0 should raise ValueError."""
        with pytest.raises(ValueError, match="daily_entry_limit"):
            LiveConfig(daily_entry_limit=-1)


class TestPositionSync:
    """Tests for _sync_positions_from_alpaca auto-close logic."""

    def _make_filled_order(
        self, filled_avg_price="140.00", filled_qty="66", filled_at="2026-02-16T15:30:00-05:00"
    ):
        return {
            "status": "filled",
            "filled_avg_price": filled_avg_price,
            "filled_qty": filled_qty,
            "filled_at": filled_at,
        }

    def test_sync_closes_position_when_stop_filled(self, db):
        """DB position not in Alpaca + stop order filled -> auto-close with correct pnl."""
        pos_id = _add_db_position(db, "AAPL", entry_price=150.0, shares=66)
        db_positions = db.get_open_positions()
        alpaca_positions = []  # AAPL not in Alpaca

        mock_client = MagicMock(spec_set=_ALPACA_SPEC_SET)
        mock_client.get_order.return_value = self._make_filled_order(
            filled_avg_price="140.00",
            filled_qty="66",
        )

        synced = _sync_positions_from_alpaca(
            db_positions,
            alpaca_positions,
            mock_client,
            db,
            "2026-02-17",
        )

        assert synced == 1
        # Verify position is closed
        open_positions = db.get_open_positions()
        assert len(open_positions) == 0

        # Verify exit details
        with db._connect() as conn:
            row = conn.execute(
                "SELECT exit_reason, exit_price, pnl, return_pct FROM positions WHERE position_id = ?",
                (pos_id,),
            ).fetchone()
        assert row["exit_reason"] == "stop_filled_sync"
        assert row["exit_price"] == 140.0
        # pnl = (140 - 150) * 66 = -660.0
        assert row["pnl"] == -660.0
        # return_pct = ((140/150) - 1) * 100 = -6.67
        assert row["return_pct"] == -6.67

    def test_sync_uses_filled_at_for_exit_date(self, db):
        """Exit date should come from filled_at timestamp, not trade_date."""
        pos_id = _add_db_position(db, "AAPL", entry_price=100.0, shares=10)
        db_positions = db.get_open_positions()

        mock_client = MagicMock(spec_set=_ALPACA_SPEC_SET)
        mock_client.get_order.return_value = self._make_filled_order(
            filled_avg_price="95.00",
            filled_qty="10",
            filled_at="2026-02-16T10:30:00-05:00",
        )

        _sync_positions_from_alpaca(
            db_positions,
            [],
            mock_client,
            db,
            "2026-02-17",
        )

        with db._connect() as conn:
            row = conn.execute(
                "SELECT exit_date FROM positions WHERE position_id = ?",
                (pos_id,),
            ).fetchone()
        assert row["exit_date"] == "2026-02-16"

    def test_sync_uses_filled_qty_for_pnl(self, db):
        """PnL should use filled_qty (60) not DB shares (66)."""
        _add_db_position(db, "AAPL", entry_price=100.0, shares=66)
        db_positions = db.get_open_positions()

        mock_client = MagicMock(spec_set=_ALPACA_SPEC_SET)
        mock_client.get_order.return_value = self._make_filled_order(
            filled_avg_price="90.00",
            filled_qty="60",
        )

        _sync_positions_from_alpaca(
            db_positions,
            [],
            mock_client,
            db,
            "2026-02-17",
        )

        with db._connect() as conn:
            row = conn.execute("SELECT pnl FROM positions WHERE ticker = 'AAPL'").fetchone()
        # pnl = (90 - 100) * 60 = -600.0
        assert row["pnl"] == -600.0

    def test_sync_skips_when_no_stop_order_id(self, db):
        """Position without stop_order_id should be skipped (not auto-closed)."""
        # Add position with no stop_order_id
        with db._connect() as conn:
            conn.execute(
                """INSERT INTO positions
                   (ticker, entry_date, entry_price, target_shares, actual_shares,
                    invested, stop_price, stop_order_id, score, grade, grade_source,
                    report_date, company_name, gap_size)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    "AAPL",
                    "2026-02-10",
                    150.0,
                    66,
                    66,
                    9900.0,
                    135.0,
                    None,
                    70.0,
                    "B",
                    "html",
                    "2026-02-07",
                    "AAPL Inc.",
                    3.0,
                ),
            )
        db_positions = db.get_open_positions()

        mock_client = MagicMock(spec_set=_ALPACA_SPEC_SET)

        synced = _sync_positions_from_alpaca(
            db_positions,
            [],
            mock_client,
            db,
            "2026-02-17",
        )

        assert synced == 0
        mock_client.get_order.assert_not_called()
        assert len(db.get_open_positions()) == 1

    def test_sync_skips_when_order_lookup_fails(self, db):
        """API error on get_order should skip (not crash)."""
        _add_db_position(db, "AAPL")
        db_positions = db.get_open_positions()

        mock_client = MagicMock(spec_set=_ALPACA_SPEC_SET)
        mock_client.get_order.side_effect = Exception("API timeout")

        synced = _sync_positions_from_alpaca(
            db_positions,
            [],
            mock_client,
            db,
            "2026-02-17",
        )

        assert synced == 0
        assert len(db.get_open_positions()) == 1

    def test_sync_skips_when_stop_not_filled(self, db):
        """Stop order with status='new' should be skipped."""
        _add_db_position(db, "AAPL")
        db_positions = db.get_open_positions()

        mock_client = MagicMock(spec_set=_ALPACA_SPEC_SET)
        mock_client.get_order.return_value = {"status": "new"}

        synced = _sync_positions_from_alpaca(
            db_positions,
            [],
            mock_client,
            db,
            "2026-02-17",
        )

        assert synced == 0
        assert len(db.get_open_positions()) == 1

    def test_sync_skips_when_no_fill_price(self, db):
        """Filled order with no filled_avg_price should be skipped."""
        _add_db_position(db, "AAPL")
        db_positions = db.get_open_positions()

        mock_client = MagicMock(spec_set=_ALPACA_SPEC_SET)
        mock_client.get_order.return_value = {
            "status": "filled",
            "filled_avg_price": None,
            "filled_qty": "66",
            "filled_at": "2026-02-16T15:30:00-05:00",
        }

        synced = _sync_positions_from_alpaca(
            db_positions,
            [],
            mock_client,
            db,
            "2026-02-17",
        )

        assert synced == 0
        assert len(db.get_open_positions()) == 1

    def test_mixed_sync_and_unresolvable(self, db):
        """AAPL(stop filled) auto-closed, MSFT(no stop_order_id) left open."""
        # AAPL: has stop_order_id (from _add_db_position)
        _add_db_position(db, "AAPL", entry_price=150.0, shares=66)
        # MSFT: no stop_order_id
        with db._connect() as conn:
            conn.execute(
                """INSERT INTO positions
                   (ticker, entry_date, entry_price, target_shares, actual_shares,
                    invested, stop_price, stop_order_id, score, grade, grade_source,
                    report_date, company_name, gap_size)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    "MSFT",
                    "2026-02-10",
                    400.0,
                    25,
                    25,
                    10000.0,
                    360.0,
                    None,
                    80.0,
                    "A",
                    "html",
                    "2026-02-07",
                    "MSFT Inc.",
                    4.0,
                ),
            )

        db_positions = db.get_open_positions()

        mock_client = MagicMock(spec_set=_ALPACA_SPEC_SET)
        # AAPL stop filled, MSFT get_order should not be called
        mock_client.get_order.return_value = self._make_filled_order(
            filled_avg_price="140.00",
            filled_qty="66",
        )

        synced = _sync_positions_from_alpaca(
            db_positions,
            [],
            mock_client,
            db,
            "2026-02-17",
        )

        assert synced == 1
        open_positions = db.get_open_positions()
        open_tickers = [p["ticker"] for p in open_positions]
        assert "AAPL" not in open_tickers
        assert "MSFT" in open_tickers


class TestPositionSyncFallback:
    """Tests for the recent-sell-fill fallback in _sync_positions_from_alpaca.

    Covers the production incident where Alpaca's bracket stop orders were
    canceled (e.g., by close_all_positions), leaving DB positions stranded
    until a market sell filled separately. The sync logic must consult
    recent sell-side fills for the ticker and reconcile from them.
    """

    @staticmethod
    def _sell_fill(
        filled_avg_price="160.00",
        filled_qty="66",
        filled_at="2026-02-16T15:45:46Z",
        order_id="manual-sell-1",
        order_type="market",
    ):
        return {
            "id": order_id,
            "symbol": "AAPL",
            "side": "sell",
            "status": "filled",
            "order_type": order_type,
            "filled_avg_price": filled_avg_price,
            "filled_qty": filled_qty,
            "filled_at": filled_at,
        }

    def test_sync_falls_back_to_recent_sell_when_stop_canceled(self, db):
        """Stop order canceled but a sell-side fill exists -> close from that fill."""
        pos_id = _add_db_position(db, "AAPL", entry_price=150.0, shares=66)
        db_positions = db.get_open_positions()

        mock_client = MagicMock(spec_set=_ALPACA_SPEC_SET)
        mock_client.get_order.return_value = {"status": "canceled"}
        mock_client.list_orders.return_value = [
            self._sell_fill(filled_avg_price="160.00", filled_qty="66"),
        ]

        synced = _sync_positions_from_alpaca(
            db_positions,
            [],  # AAPL not in Alpaca (already closed)
            mock_client,
            db,
            "2026-02-17",
        )

        assert synced == 1
        with db._connect() as conn:
            row = conn.execute(
                "SELECT exit_reason, exit_price, exit_date, pnl, return_pct "
                "FROM positions WHERE position_id = ?",
                (pos_id,),
            ).fetchone()
        assert row["exit_reason"] == "manual_sell_sync"
        assert row["exit_price"] == 160.0
        # pnl = (160 - 150) * 66 = 660
        assert row["pnl"] == 660.0
        assert row["return_pct"] == 6.67
        assert row["exit_date"] == "2026-02-16"

    def test_sync_falls_back_when_no_stop_order_id(self, db):
        """No stop_order_id at all but a sell fill exists -> close from that fill."""
        # Insert position without stop_order_id
        with db._connect() as conn:
            conn.execute(
                """INSERT INTO positions
                   (ticker, entry_date, entry_price, target_shares, actual_shares,
                    invested, stop_price, stop_order_id, score, grade, grade_source,
                    report_date, company_name, gap_size)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    "AAPL",
                    "2026-02-10",
                    150.0,
                    66,
                    66,
                    9900.0,
                    135.0,
                    None,
                    70.0,
                    "B",
                    "html",
                    "2026-02-07",
                    "AAPL Inc.",
                    3.0,
                ),
            )
        db_positions = db.get_open_positions()

        mock_client = MagicMock(spec_set=_ALPACA_SPEC_SET)
        mock_client.list_orders.return_value = [
            self._sell_fill(filled_avg_price="155.00", filled_qty="66"),
        ]

        synced = _sync_positions_from_alpaca(
            db_positions,
            [],
            mock_client,
            db,
            "2026-02-17",
        )

        assert synced == 1
        # get_order should not be called (no stop_order_id)
        mock_client.get_order.assert_not_called()
        # list_orders should be queried
        mock_client.list_orders.assert_called_once()
        with db._connect() as conn:
            row = conn.execute(
                "SELECT exit_reason, exit_price FROM positions WHERE ticker = 'AAPL'"
            ).fetchone()
        assert row["exit_reason"] == "manual_sell_sync"
        assert row["exit_price"] == 155.0

    def test_sync_skips_when_stop_canceled_and_no_recent_sell(self, db):
        """Stop canceled and no sell fill found -> skip (no error, position remains open)."""
        _add_db_position(db, "AAPL", entry_price=150.0, shares=66)
        db_positions = db.get_open_positions()

        mock_client = MagicMock(spec_set=_ALPACA_SPEC_SET)
        mock_client.get_order.return_value = {"status": "canceled"}
        mock_client.list_orders.return_value = []  # No sell fills

        synced = _sync_positions_from_alpaca(
            db_positions,
            [],
            mock_client,
            db,
            "2026-02-17",
        )

        assert synced == 0
        assert len(db.get_open_positions()) == 1

    def test_sync_ignores_sells_at_or_before_entry_date(self, db):
        """Old sell fills (before the position was opened) must be ignored."""
        # Position opened on 2026-02-10
        _add_db_position(db, "AAPL", entry_price=150.0, shares=66, entry_date="2026-02-10")
        db_positions = db.get_open_positions()

        mock_client = MagicMock(spec_set=_ALPACA_SPEC_SET)
        mock_client.get_order.return_value = {"status": "canceled"}
        # Sell fill from 2025 (before entry) — must NOT be used
        mock_client.list_orders.return_value = [
            self._sell_fill(
                filled_avg_price="200.00",
                filled_qty="50",
                filled_at="2025-09-15T15:30:00Z",
                order_id="stale-1",
            ),
        ]

        synced = _sync_positions_from_alpaca(
            db_positions,
            [],
            mock_client,
            db,
            "2026-02-17",
        )

        assert synced == 0
        assert len(db.get_open_positions()) == 1

    def test_sync_picks_most_recent_sell_when_multiple(self, db):
        """If multiple post-entry sell fills exist, the newest is used."""
        _add_db_position(db, "AAPL", entry_price=150.0, shares=66, entry_date="2026-02-10")
        db_positions = db.get_open_positions()

        mock_client = MagicMock(spec_set=_ALPACA_SPEC_SET)
        mock_client.get_order.return_value = {"status": "canceled"}
        # list_orders returns desc by default; most-recent first
        mock_client.list_orders.return_value = [
            self._sell_fill(
                filled_avg_price="170.00",
                filled_qty="66",
                filled_at="2026-02-16T15:45:46Z",
                order_id="newest",
            ),
            self._sell_fill(
                filled_avg_price="155.00",
                filled_qty="33",
                filled_at="2026-02-12T10:00:00Z",
                order_id="older",
            ),
        ]

        synced = _sync_positions_from_alpaca(
            db_positions,
            [],
            mock_client,
            db,
            "2026-02-17",
        )

        assert synced == 1
        with db._connect() as conn:
            row = conn.execute(
                "SELECT exit_price, exit_date FROM positions WHERE ticker = 'AAPL'"
            ).fetchone()
        assert row["exit_price"] == 170.0
        assert row["exit_date"] == "2026-02-16"

    def test_stop_filled_takes_precedence_over_fallback(self, db):
        """If stop is filled, use it directly; do NOT consult list_orders."""
        _add_db_position(db, "AAPL", entry_price=150.0, shares=66)
        db_positions = db.get_open_positions()

        mock_client = MagicMock(spec_set=_ALPACA_SPEC_SET)
        mock_client.get_order.return_value = {
            "status": "filled",
            "filled_avg_price": "135.00",
            "filled_qty": "66",
            "filled_at": "2026-02-16T15:30:00-05:00",
        }

        synced = _sync_positions_from_alpaca(
            db_positions,
            [],
            mock_client,
            db,
            "2026-02-17",
        )

        assert synced == 1
        # Fallback path must not be invoked
        mock_client.list_orders.assert_not_called()
        with db._connect() as conn:
            row = conn.execute(
                "SELECT exit_reason, exit_price FROM positions WHERE ticker = 'AAPL'"
            ).fetchone()
        assert row["exit_reason"] == "stop_filled_sync"
        assert row["exit_price"] == 135.0

    def test_sync_skips_when_list_orders_fails(self, db):
        """API error on list_orders should not crash the sync run."""
        _add_db_position(db, "AAPL", entry_price=150.0, shares=66)
        db_positions = db.get_open_positions()

        mock_client = MagicMock(spec_set=_ALPACA_SPEC_SET)
        mock_client.get_order.return_value = {"status": "canceled"}
        mock_client.list_orders.side_effect = Exception("rate limited")

        synced = _sync_positions_from_alpaca(
            db_positions,
            [],
            mock_client,
            db,
            "2026-02-17",
        )

        assert synced == 0
        assert len(db.get_open_positions()) == 1


class TestE2EPipeline:
    """D1: End-to-end integration tests."""

    def test_json_to_signals_e2e(self, db, config, price_fetcher):
        """JSON candidates -> signal generation -> entries with qty > 0."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            # Write HTML report — tickers/prices must match JSON for cross-validation
            report = _write_fake_report(
                tmp_dir,
                report_date="2026-02-19",
                candidates=[("GRMN", 92, "A", 248.93), ("PLTR", 78, "B", 35.0)],
            )
            # Write JSON candidates (preferred source)
            json_data = {
                "report_date": "2026-02-19",
                "candidates": [
                    {"ticker": "GRMN", "grade": "A", "score": 92.5, "price": 248.93},
                    {"ticker": "PLTR", "grade": "B", "score": 78, "price": 35.0},
                ],
            }
            json_path = os.path.join(tmp_dir, "earnings_trade_candidates_2026-02-19.json")
            with open(json_path, "w") as f:
                json.dump(json_data, f)

            result = generate_signals(
                config=config,
                state_db=db,
                alpaca_client=None,
                price_fetcher=price_fetcher,
                report_file=report,
                output_dir=os.path.join(tmp_dir, "signals"),
                trade_date="2026-02-19",
                run_id="test-e2e-json",
            )

        ema = result["execution"]
        assert len(ema["entries"]) >= 1
        for entry in ema["entries"]:
            assert entry["qty"] > 0
            assert entry["stop_price"] > 0
            assert entry["grade"] in ("A", "B", "C", "D")
        assert ema["price_validation_failed"] is False

    def test_executor_compatible_output(self, db, config, price_fetcher):
        """Generated signal JSON matches executor expected format."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            report = _write_fake_report(
                tmp_dir,
                report_date="2026-02-19",
                candidates=[("CRDO", 92, "A", 80.0)],
            )
            result = generate_signals(
                config=config,
                state_db=db,
                alpaca_client=None,
                price_fetcher=price_fetcher,
                report_file=report,
                output_dir=os.path.join(tmp_dir, "signals"),
                trade_date="2026-02-19",
                run_id="test-e2e-compat",
            )

        for key in ("execution", "shadow"):
            entries = result[key]["entries"]
            for entry in entries:
                assert isinstance(entry["ticker"], str)
                assert isinstance(entry["qty"], int)
                assert entry["qty"] > 0
                assert isinstance(entry["stop_price"], float)
                assert entry["stop_price"] > 0
                assert entry["grade"] in ("A", "B", "C", "D")


class TestDeriveJsonPath:
    """Tests for _derive_json_path helper."""

    def test_standard_html_path(self):
        result = _derive_json_path("reports/earnings_trade_analysis_2026-02-19.html")
        assert result == "reports/earnings_trade_candidates_2026-02-19.json"

    def test_absolute_path(self):
        result = _derive_json_path("/home/user/reports/earnings_trade_analysis_2026-02-19.html")
        assert result == "/home/user/reports/earnings_trade_candidates_2026-02-19.json"

    def test_no_date_in_filename(self):
        result = _derive_json_path("reports/some_report.html")
        assert result is None

    def test_preserves_directory(self, tmp_path):
        result = _derive_json_path(str(tmp_path / "earnings_trade_analysis_2026-02-17.html"))
        assert result == str(tmp_path / "earnings_trade_candidates_2026-02-17.json")


class TestJsonSchemaValidation:
    """JSON candidates file is the single source of truth.

    Missing or schema-violating JSON blocks entries (price_validation_failed=True)
    while exits keep running.
    """

    def test_json_missing_blocks_entries(self, db, config, price_fetcher):
        """No JSON file → entries blocked, exits flow still runs."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            report = _write_fake_report(
                tmp_dir,
                report_date="2026-02-19",
                candidates=[("TS", 80, "B", 50.0)],
                write_json=False,
            )
            result = generate_signals(
                config=config,
                state_db=db,
                alpaca_client=None,
                price_fetcher=price_fetcher,
                report_file=report,
                output_dir=os.path.join(tmp_dir, "signals"),
                trade_date="2026-02-19",
                run_id="test-json-missing",
            )

        ema = result["execution"]
        assert ema["price_validation_failed"] is True
        assert ema["entries"] == []

    def test_json_empty_candidates_ok(self, db, config, price_fetcher):
        """Empty candidates list (no-stocks day) → no validation failure."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            report = _write_fake_report(
                tmp_dir,
                report_date="2026-02-19",
                candidates=[("TS", 80, "B", 50.0)],
                json_override={
                    "report_date": "2026-02-19",
                    "candidates": [],
                },
            )
            result = generate_signals(
                config=config,
                state_db=db,
                alpaca_client=None,
                price_fetcher=price_fetcher,
                report_file=report,
                output_dir=os.path.join(tmp_dir, "signals"),
                trade_date="2026-02-19",
                run_id="test-empty-ok",
            )

        ema = result["execution"]
        assert ema["price_validation_failed"] is False
        assert ema["entries"] == []

    def test_json_invalid_grade_blocks(self, db, config, price_fetcher):
        """grade='E' (not in {A,B,C,D}) → block entries."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            report = _write_fake_report(
                tmp_dir,
                report_date="2026-02-19",
                candidates=[("TS", 80, "B", 50.0)],
                json_override={
                    "report_date": "2026-02-19",
                    "candidates": [{"ticker": "TS", "grade": "E", "score": 80, "price": 50.0}],
                },
            )
            result = generate_signals(
                config=config,
                state_db=db,
                alpaca_client=None,
                price_fetcher=price_fetcher,
                report_file=report,
                output_dir=os.path.join(tmp_dir, "signals"),
                trade_date="2026-02-19",
                run_id="test-bad-grade",
            )

        assert result["execution"]["price_validation_failed"] is True
        assert result["execution"]["entries"] == []

    def test_json_invalid_ticker_blocks(self, db, config, price_fetcher):
        """ticker='$$$' (regex mismatch) → block."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            report = _write_fake_report(
                tmp_dir,
                report_date="2026-02-19",
                candidates=[("TS", 80, "B", 50.0)],
                json_override={
                    "report_date": "2026-02-19",
                    "candidates": [{"ticker": "$$$", "grade": "B", "score": 80, "price": 50.0}],
                },
            )
            result = generate_signals(
                config=config,
                state_db=db,
                alpaca_client=None,
                price_fetcher=price_fetcher,
                report_file=report,
                output_dir=os.path.join(tmp_dir, "signals"),
                trade_date="2026-02-19",
                run_id="test-bad-ticker",
            )

        assert result["execution"]["price_validation_failed"] is True

    def test_json_dollar_prefix_ticker_blocks(self, db, config, price_fetcher):
        """ticker='$AAPL' (loose parser would silently strip) → block in strict mode."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            report = _write_fake_report(
                tmp_dir,
                report_date="2026-02-19",
                candidates=[("AAPL", 80, "B", 50.0)],
                json_override={
                    "report_date": "2026-02-19",
                    "candidates": [{"ticker": "$AAPL", "grade": "B", "score": 80, "price": 50.0}],
                },
            )
            result = generate_signals(
                config=config,
                state_db=db,
                alpaca_client=None,
                price_fetcher=price_fetcher,
                report_file=report,
                output_dir=os.path.join(tmp_dir, "signals"),
                trade_date="2026-02-19",
                run_id="test-dollar-prefix",
            )

        assert result["execution"]["price_validation_failed"] is True

    def test_json_lowercase_grade_blocks(self, db, config, price_fetcher):
        """grade='a' (loose parser would silently uppercase) → block in strict mode."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            report = _write_fake_report(
                tmp_dir,
                report_date="2026-02-19",
                candidates=[("TS", 80, "B", 50.0)],
                json_override={
                    "report_date": "2026-02-19",
                    "candidates": [{"ticker": "TS", "grade": "a", "score": 80, "price": 50.0}],
                },
            )
            result = generate_signals(
                config=config,
                state_db=db,
                alpaca_client=None,
                price_fetcher=price_fetcher,
                report_file=report,
                output_dir=os.path.join(tmp_dir, "signals"),
                trade_date="2026-02-19",
                run_id="test-lower-grade",
            )

        assert result["execution"]["price_validation_failed"] is True

    def test_json_negative_price_blocks(self, db, config, price_fetcher):
        """price=-1.0 → loose parser drops, strict raises."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            report = _write_fake_report(
                tmp_dir,
                report_date="2026-02-19",
                candidates=[("TS", 80, "B", 50.0)],
                json_override={
                    "report_date": "2026-02-19",
                    "candidates": [{"ticker": "TS", "grade": "B", "score": 80, "price": -1.0}],
                },
            )
            result = generate_signals(
                config=config,
                state_db=db,
                alpaca_client=None,
                price_fetcher=price_fetcher,
                report_file=report,
                output_dir=os.path.join(tmp_dir, "signals"),
                trade_date="2026-02-19",
                run_id="test-neg-price",
            )

        assert result["execution"]["price_validation_failed"] is True

    def test_json_score_out_of_range_blocks(self, db, config, price_fetcher):
        """score=150 (>100) → block."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            report = _write_fake_report(
                tmp_dir,
                report_date="2026-02-19",
                candidates=[("TS", 80, "B", 50.0)],
                json_override={
                    "report_date": "2026-02-19",
                    "candidates": [{"ticker": "TS", "grade": "B", "score": 150, "price": 50.0}],
                },
            )
            result = generate_signals(
                config=config,
                state_db=db,
                alpaca_client=None,
                price_fetcher=price_fetcher,
                report_file=report,
                output_dir=os.path.join(tmp_dir, "signals"),
                trade_date="2026-02-19",
                run_id="test-bad-score",
            )

        assert result["execution"]["price_validation_failed"] is True

    def test_json_duplicate_ticker_blocks(self, db, config, price_fetcher):
        """Same ticker twice → block."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            report = _write_fake_report(
                tmp_dir,
                report_date="2026-02-19",
                candidates=[("TS", 80, "B", 50.0)],
                json_override={
                    "report_date": "2026-02-19",
                    "candidates": [
                        {"ticker": "TS", "grade": "B", "score": 80, "price": 50.0},
                        {"ticker": "TS", "grade": "A", "score": 90, "price": 51.0},
                    ],
                },
            )
            result = generate_signals(
                config=config,
                state_db=db,
                alpaca_client=None,
                price_fetcher=price_fetcher,
                report_file=report,
                output_dir=os.path.join(tmp_dir, "signals"),
                trade_date="2026-02-19",
                run_id="test-dup-ticker",
            )

        assert result["execution"]["price_validation_failed"] is True

    def test_json_string_score_blocks(self, db, config, price_fetcher):
        """score='80' (string, would coerce in loose parser) → block in strict mode."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            report = _write_fake_report(
                tmp_dir,
                report_date="2026-02-19",
                candidates=[("TS", 80, "B", 50.0)],
                json_override={
                    "report_date": "2026-02-19",
                    "candidates": [{"ticker": "TS", "grade": "B", "score": "80", "price": 50.0}],
                },
            )
            result = generate_signals(
                config=config,
                state_db=db,
                alpaca_client=None,
                price_fetcher=price_fetcher,
                report_file=report,
                output_dir=os.path.join(tmp_dir, "signals"),
                trade_date="2026-02-19",
                run_id="test-str-score",
            )

        assert result["execution"]["price_validation_failed"] is True

    def test_json_nan_price_blocks(self, db, config, price_fetcher):
        """price=NaN → block (math.isfinite check)."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            report = _write_fake_report(
                tmp_dir,
                report_date="2026-02-19",
                candidates=[("TS", 80, "B", 50.0)],
                json_override={
                    "report_date": "2026-02-19",
                    "candidates": [
                        {
                            "ticker": "TS",
                            "grade": "B",
                            "score": 80,
                            "price": float("nan"),
                        }
                    ],
                },
            )
            # json.dump won't write NaN by default; use allow_nan=True via override
            json_path = os.path.join(tmp_dir, "earnings_trade_candidates_2026-02-19.json")
            with open(json_path, "w") as f:
                json.dump(
                    {
                        "report_date": "2026-02-19",
                        "candidates": [
                            {
                                "ticker": "TS",
                                "grade": "B",
                                "score": 80,
                                "price": float("nan"),
                            }
                        ],
                    },
                    f,
                    allow_nan=True,
                )
            result = generate_signals(
                config=config,
                state_db=db,
                alpaca_client=None,
                price_fetcher=price_fetcher,
                report_file=report,
                output_dir=os.path.join(tmp_dir, "signals"),
                trade_date="2026-02-19",
                run_id="test-nan-price",
            )

        assert result["execution"]["price_validation_failed"] is True


# ---------------------------------------------------------------------------
# Recovery tests for _recover_untracked_positions
# ---------------------------------------------------------------------------


class TestRecoverUntrackedPositions:
    """Tests for _recover_untracked_positions function."""

    @pytest.fixture
    def pending_linc(self, db):
        date = "2026-02-23"
        return db.add_order(
            f"{date}_LINC_entry_buy",
            "LINC",
            "buy",
            "entry",
            date,
            10,
            alpaca_order_id="buy",
            planned_stop_price=45,
        )

    @pytest.mark.parametrize("second_entry", [False, True])
    def test_defer_interrupted_or_ambiguous_protection_to_poll(
        self, db, alert, pending_linc, second_entry
    ):
        if second_entry:
            db.add_order(
                "2026-02-24_LINC_entry_buy",
                "LINC",
                "buy",
                "entry",
                "2026-02-24",
                10,
                alpaca_order_id="buy2",
                planned_stop_price=45,
            )
        else:
            db.update_order_status(pending_linc, "protection_pending", fill_price=50, filled_qty=10)
            db.add_order(
                "2026-02-23_LINC_stop_sell",
                "LINC",
                "sell",
                "stop",
                "2026-02-23",
                10,
                alpaca_order_id="prior-stop",
            )
        before = db.get_pending_orders("2026-02-24", "entry", "buy", include_prior_entries=True)
        client = MagicMock(spec_set=_ALPACA_SPEC_SET)
        holdings = [{"symbol": "LINC", "qty": "10", "side": "long"}]
        assert _recover_untracked_positions([], holdings, client, db, "2026-02-24") == []
        assert (
            db.get_pending_orders("2026-02-24", "entry", "buy", include_prior_entries=True)
            == before
        )
        assert not db.get_open_positions()
        client.get_order.assert_not_called()
        client.place_order.assert_not_called()
        assert db.is_kill_switch_on()
        alert.assert_called_once()

    @pytest.mark.usefixtures("pending_linc")
    def test_defer_when_entry_lookup_fails(self, db, alert):
        client = MagicMock(spec_set=_ALPACA_SPEC_SET)
        client.get_order.side_effect = TimeoutError()
        holdings = [{"symbol": "LINC", "qty": "10", "side": "long"}]
        assert _recover_untracked_positions([], holdings, client, db, "2026-02-24") == []
        assert db.get_order_by_client_id("2026-02-23_LINC_entry_buy")["status"] == "pending"
        client.place_order.assert_not_called()
        assert db.is_kill_switch_on()
        alert.assert_called_once()

    @pytest.mark.usefixtures("pending_linc")
    @pytest.mark.parametrize(
        ("qty", "side", "filled"),
        [("5", "long", "10"), ("10", "short", "10"), ("10", "long", "10.5"), (None, "long", "10")],
    )
    def test_defer_unmatched_holding_before_stop_submission(self, db, alert, qty, side, filled):
        cid = "2026-02-23_LINC_entry_buy"
        client = MagicMock(spec_set=_ALPACA_SPEC_SET)
        client.get_order.return_value = {
            "id": "buy",
            "status": "filled",
            "filled_qty": filled,
            "filled_avg_price": "50",
        }
        holdings = [{"symbol": "LINC", "qty": qty, "side": side}]
        assert _recover_untracked_positions([], holdings, client, db, "2026-02-24") == []
        assert db.get_order_by_client_id(cid)["status"] == "pending"
        assert not db.get_open_positions()
        client.place_order.assert_not_called()
        assert db.is_kill_switch_on()
        alert.assert_called_once()

    @pytest.mark.usefixtures("pending_linc")
    def test_interrupted_recovery_cannot_repeat_stop_post(self, db, alert):
        cid = "2026-02-23_LINC_entry_buy"
        client = MagicMock(spec_set=_ALPACA_SPEC_SET)
        client.get_order.return_value = {
            "id": "buy",
            "status": "filled",
            "filled_qty": "10",
            "filled_avg_price": "50",
        }
        client.get_order_by_client_id.return_value = None
        client.place_order.side_effect = KeyboardInterrupt
        holdings = [{"symbol": "LINC", "qty": "10", "side": "long"}]
        with pytest.raises(KeyboardInterrupt):
            _recover_untracked_positions([], holdings, client, db, "2026-02-24")
        assert _recover_untracked_positions([], holdings, client, db, "2026-02-25") == []
        assert db.get_order_by_client_id(cid)["status"] == "protection_pending"
        client.place_order.assert_called_once()
        assert db.is_kill_switch_on()
        alert.assert_called_once()

    def test_recover_filled_order_from_previous_day(self, db):
        """Recover a position from a previous day's pending order (date-agnostic)."""
        # Pending order from 2026-02-23 (previous day)
        db.add_order(
            client_order_id="2026-02-23_LINC_entry_buy",
            ticker="LINC",
            side="buy",
            intent="entry",
            trade_date="2026-02-23",
            qty=10,
            alpaca_order_id="alp-linc-001",
            planned_stop_price=45.0,
        )

        db_positions = []  # No positions in DB
        alpaca_positions = [{"symbol": "LINC", "qty": "10"}]

        mock_client = MagicMock(spec_set=_ALPACA_SPEC_SET)
        # Alpaca says the order is filled
        mock_client.get_order.return_value = {
            "id": "alp-linc-001",
            "status": "filled",
            "filled_avg_price": "50.0",
            "filled_qty": "10",
            "legs": [],
        }
        mock_client.get_order_by_client_id.return_value = None
        mock_client.place_order.return_value = {"id": "alp-stop-linc-001"}

        result = _recover_untracked_positions(
            db_positions, alpaca_positions, mock_client, db, "2026-02-24"
        )

        # Should have recovered the position
        assert len(result) == 1
        assert result[0]["ticker"] == "LINC"
        assert result[0]["entry_price"] == 50.0
        assert result[0]["entry_date"] == "2026-02-23"  # Original trade_date
        assert result[0]["stop_order_id"] == "alp-stop-linc-001"

        # Verify DB order updated to filled
        order = db.get_order_by_client_id("2026-02-23_LINC_entry_buy")
        assert order["status"] == "filled"
        assert order["fill_price"] == 50.0

        # Verify stop was placed
        mock_client.place_order.assert_called_once()
        call_kwargs = mock_client.place_order.call_args.kwargs
        assert call_kwargs["type"] == "stop"
        assert call_kwargs["stop_price"] == 45.0

    def test_recover_skips_when_no_pending_order(self, db):
        """No pending order in DB for the ticker — skip, let reconcile handle."""
        db_positions = []
        alpaca_positions = [{"symbol": "UNKNOWN", "qty": "10"}]

        mock_client = MagicMock(spec_set=_ALPACA_SPEC_SET)
        result = _recover_untracked_positions(
            db_positions, alpaca_positions, mock_client, db, "2026-02-24"
        )

        # No recovery, positions unchanged
        assert result == []
        mock_client.get_order.assert_not_called()

    def test_recover_skips_when_still_pending(self, db):
        """Order is still pending on Alpaca — do not recover yet."""
        db.add_order(
            client_order_id="2026-02-23_VIV_entry_buy",
            ticker="VIV",
            side="buy",
            intent="entry",
            trade_date="2026-02-23",
            qty=5,
            alpaca_order_id="alp-viv-001",
            planned_stop_price=20.0,
        )

        db_positions = []
        alpaca_positions = [{"symbol": "VIV", "qty": "5"}]

        mock_client = MagicMock(spec_set=_ALPACA_SPEC_SET)
        mock_client.get_order.return_value = {
            "id": "alp-viv-001",
            "status": "accepted",
            "legs": [],
        }

        result = _recover_untracked_positions(
            db_positions, alpaca_positions, mock_client, db, "2026-02-24"
        )

        # No recovery
        assert result == []
        # Order status should not have been changed
        order = db.get_order_by_client_id("2026-02-23_VIV_entry_buy")
        assert order["status"] == "pending"

    def test_recover_does_not_double_place_stop_bracket(self, db):
        """Bracket order with active stop leg — reuse, don't place new stop."""
        db.add_order(
            client_order_id="2026-02-23_LINC_entry_buy",
            ticker="LINC",
            side="buy",
            intent="entry",
            trade_date="2026-02-23",
            qty=10,
            alpaca_order_id="alp-linc-001",
            planned_stop_price=45.0,
        )

        db_positions = []
        alpaca_positions = [{"symbol": "LINC", "qty": "10"}]

        mock_client = MagicMock(spec_set=_ALPACA_SPEC_SET)
        mock_client.get_order.return_value = {
            "id": "alp-linc-001",
            "status": "filled",
            "filled_avg_price": "50.0",
            "filled_qty": "10",
            "legs": [{"id": "alp-stop-leg-001", "status": "new"}],
        }

        result = _recover_untracked_positions(
            db_positions, alpaca_positions, mock_client, db, "2026-02-24"
        )

        assert len(result) == 1
        assert result[0]["stop_order_id"] == "alp-stop-leg-001"
        # place_order should NOT be called (stop already exists as bracket leg)
        mock_client.place_order.assert_not_called()

    def test_recover_does_not_double_place_stop_existing(self, db):
        """Existing stop order in DB — verified active on Alpaca, reuse it."""
        db.add_order(
            client_order_id="2026-02-23_LINC_entry_buy",
            ticker="LINC",
            side="buy",
            intent="entry",
            trade_date="2026-02-23",
            qty=10,
            alpaca_order_id="alp-linc-001",
            planned_stop_price=45.0,
        )
        # Existing stop order in DB
        db.add_order(
            client_order_id="2026-02-23_LINC_stop_sell",
            ticker="LINC",
            side="sell",
            intent="stop",
            trade_date="2026-02-23",
            qty=10,
            alpaca_order_id="alp-stop-existing-001",
        )

        db_positions = []
        alpaca_positions = [{"symbol": "LINC", "qty": "10"}]

        mock_client = MagicMock(spec_set=_ALPACA_SPEC_SET)

        def _get_order(order_id):
            if order_id == "alp-linc-001":
                return {
                    "id": "alp-linc-001",
                    "status": "filled",
                    "filled_avg_price": "50.0",
                    "filled_qty": "10",
                    "legs": [],
                }
            if order_id == "alp-stop-existing-001":
                # Step 2 verification: stop is still active on Alpaca
                return {"id": "alp-stop-existing-001", "status": "accepted"}
            raise ValueError(f"unexpected order_id: {order_id}")

        mock_client.get_order.side_effect = _get_order

        result = _recover_untracked_positions(
            db_positions, alpaca_positions, mock_client, db, "2026-02-24"
        )

        assert len(result) == 1
        assert result[0]["stop_order_id"] == "alp-stop-existing-001"
        # place_order should NOT be called (stop verified active on Alpaca)
        mock_client.place_order.assert_not_called()

    def test_recover_stale_db_stop_falls_through_to_step3(self, db):
        """Step 2: DB stop is stale (canceled on Alpaca) — falls through to Step 3."""
        db.add_order(
            client_order_id="2026-02-23_LINC_entry_buy",
            ticker="LINC",
            side="buy",
            intent="entry",
            trade_date="2026-02-23",
            qty=10,
            alpaca_order_id="alp-linc-001",
            planned_stop_price=45.0,
        )
        # Stale stop order in DB (pending in DB, but canceled on Alpaca)
        db.add_order(
            client_order_id="2026-02-23_LINC_stop_sell",
            ticker="LINC",
            side="sell",
            intent="stop",
            trade_date="2026-02-23",
            qty=10,
            alpaca_order_id="alp-stop-stale-001",
        )

        db_positions = []
        alpaca_positions = [{"symbol": "LINC", "qty": "10"}]

        mock_client = MagicMock(spec_set=_ALPACA_SPEC_SET)

        def _get_order(order_id):
            if order_id == "alp-linc-001":
                return {
                    "id": "alp-linc-001",
                    "status": "filled",
                    "filled_avg_price": "50.0",
                    "filled_qty": "10",
                    "legs": [],
                }
            if order_id == "alp-stop-stale-001":
                # Step 2 verification: stop is canceled on Alpaca (stale)
                return {"id": "alp-stop-stale-001", "status": "canceled"}
            raise ValueError(f"unexpected order_id: {order_id}")

        mock_client.get_order.side_effect = _get_order
        # Step 3: no existing stop on Alpaca either → new stop placed
        mock_client.get_order_by_client_id.return_value = None
        mock_client.place_order.return_value = {"id": "alp-stop-new-001"}

        result = _recover_untracked_positions(
            db_positions, alpaca_positions, mock_client, db, "2026-02-24"
        )

        assert len(result) == 1
        assert result[0]["stop_order_id"] == "alp-stop-new-001"
        # A new stop was placed because DB stop was stale
        mock_client.place_order.assert_called_once()

    # -- C1: stop placement failure → kill switch + position recorded ----------

    def test_recover_stop_failure_activates_kill_switch(self, db, alert):
        """place_order raises for stop → kill switch ON, position still recorded."""
        db.add_order(
            client_order_id="2026-02-23_LINC_entry_buy",
            ticker="LINC",
            side="buy",
            intent="entry",
            trade_date="2026-02-23",
            qty=10,
            alpaca_order_id="alp-linc-001",
            planned_stop_price=45.0,
        )

        mock_client = MagicMock(spec_set=_ALPACA_SPEC_SET)
        mock_client.get_order.return_value = {
            "id": "alp-linc-001",
            "status": "filled",
            "filled_avg_price": "50.0",
            "filled_qty": "10",
            "legs": [],
        }
        mock_client.get_order_by_client_id.return_value = None
        mock_client.place_order.side_effect = Exception("network error")

        result = _recover_untracked_positions(
            [], [{"symbol": "LINC", "qty": "10"}], mock_client, db, "2026-02-24"
        )

        # Position must be recorded despite stop failure
        assert len(result) == 1
        assert result[0]["ticker"] == "LINC"
        # Kill switch must be ON
        alert.assert_called_once()
        assert db.is_kill_switch_on() is True

    # -- C2: Step 3 Alpaca lookup fails → skip new stop, kill switch ----------

    def test_recover_step3_alpaca_error_skips_new_stop_and_kill_switch(self, db):
        """Step 3 API error → no new stop placed, kill switch ON, position recorded."""
        db.add_order(
            client_order_id="2026-02-23_LINC_entry_buy",
            ticker="LINC",
            side="buy",
            intent="entry",
            trade_date="2026-02-23",
            qty=10,
            alpaca_order_id="alp-linc-001",
            planned_stop_price=45.0,
        )

        mock_client = MagicMock(spec_set=_ALPACA_SPEC_SET)
        mock_client.get_order.return_value = {
            "id": "alp-linc-001",
            "status": "filled",
            "filled_avg_price": "50.0",
            "filled_qty": "10",
            "legs": [],
        }
        # Step 2: no DB stop
        # Step 3: Alpaca lookup fails
        mock_client.get_order_by_client_id.side_effect = Exception("Alpaca API down")

        result = _recover_untracked_positions(
            [], [{"symbol": "LINC", "qty": "10"}], mock_client, db, "2026-02-24"
        )

        # Position must be recorded
        assert len(result) == 1
        assert result[0]["ticker"] == "LINC"
        # place_order should NOT be called (step 3 failed → skip new stop)
        mock_client.place_order.assert_not_called()
        # Kill switch must be ON
        assert db.is_kill_switch_on() is True

    # -- Step 3 reuses Alpaca stop -----------------------------------------------

    def test_recover_reuses_alpaca_stop_step3(self, db):
        """Step 3 finds an active stop on Alpaca → reuse it, no new placement."""
        db.add_order(
            client_order_id="2026-02-23_LINC_entry_buy",
            ticker="LINC",
            side="buy",
            intent="entry",
            trade_date="2026-02-23",
            qty=10,
            alpaca_order_id="alp-linc-001",
            planned_stop_price=45.0,
        )

        mock_client = MagicMock(spec_set=_ALPACA_SPEC_SET)
        mock_client.get_order.return_value = {
            "id": "alp-linc-001",
            "status": "filled",
            "filled_avg_price": "50.0",
            "filled_qty": "10",
            "legs": [],
        }
        # Step 2 uses state_db (real DB), not mock_client
        # Step 3 uses alpaca_client.get_order_by_client_id → return active stop
        mock_client.get_order_by_client_id.return_value = {
            "id": "alp-stop-from-alpaca",
            "status": "new",
        }

        result = _recover_untracked_positions(
            [], [{"symbol": "LINC", "qty": "10"}], mock_client, db, "2026-02-24"
        )

        assert len(result) == 1
        assert result[0]["stop_order_id"] == "alp-stop-from-alpaca"
        mock_client.place_order.assert_not_called()

    # -- M2: idempotent — no duplicate position -----------------------------------

    def test_recover_idempotent_no_duplicate_position(self, db):
        """M2: If position already recorded in DB, don't insert a duplicate.

        Pass db_positions=[] so LINC appears in 'untracked' and the function
        actually reaches the M2 idempotency check (get_open_positions inside
        the recovery loop).  Also add a stop order record so Steps 1-3 find
        it and skip new stop placement — isolating the M2 assertion.
        """
        db.add_order(
            client_order_id="2026-02-23_LINC_entry_buy",
            ticker="LINC",
            side="buy",
            intent="entry",
            trade_date="2026-02-23",
            qty=10,
            alpaca_order_id="alp-linc-001",
            planned_stop_price=45.0,
        )
        # Existing stop order record in DB (Step 2 will find this)
        db.add_order(
            client_order_id="2026-02-23_LINC_stop_sell",
            ticker="LINC",
            side="sell",
            intent="stop",
            trade_date="2026-02-23",
            qty=10,
            alpaca_order_id="alp-stop-linc-001",
        )
        # Position already exists in DB (but NOT passed in db_positions)
        db.add_position(
            ticker="LINC",
            entry_date="2026-02-23",
            entry_price=50.0,
            target_shares=10,
            actual_shares=10,
            invested=500.0,
            stop_price=45.0,
            stop_order_id="alp-stop-linc-001",
            score=None,
            grade=None,
            grade_source=None,
            report_date=None,
            company_name=None,
            gap_size=None,
        )

        mock_client = MagicMock(spec_set=_ALPACA_SPEC_SET)

        def _get_order(order_id):
            if order_id == "alp-linc-001":
                return {
                    "id": "alp-linc-001",
                    "status": "filled",
                    "filled_avg_price": "50.0",
                    "filled_qty": "10",
                    "legs": [],
                }
            if order_id == "alp-stop-linc-001":
                # Step 2 verification: stop is active on Alpaca
                return {"id": "alp-stop-linc-001", "status": "accepted"}
            raise ValueError(f"unexpected order_id: {order_id}")

        mock_client.get_order.side_effect = _get_order

        _recover_untracked_positions(
            [],  # Empty — LINC appears in 'untracked', reaches M2 check
            [{"symbol": "LINC", "qty": "10"}],
            mock_client,
            db,
            "2026-02-24",
        )

        # M2 path: position already exists → skip add_position, no duplicate
        positions = db.get_open_positions()
        assert len(positions) == 1  # Still just one
        # Stop already found in Step 2 — no new stop placed
        mock_client.place_order.assert_not_called()

    # -- M3: string/float qty handling -------------------------------------------

    def test_recover_handles_string_float_qty(self, db):
        """filled_qty='10.0' (string float) is parsed correctly."""
        db.add_order(
            client_order_id="2026-02-23_LINC_entry_buy",
            ticker="LINC",
            side="buy",
            intent="entry",
            trade_date="2026-02-23",
            qty=10,
            alpaca_order_id="alp-linc-001",
            planned_stop_price=45.0,
        )

        mock_client = MagicMock(spec_set=_ALPACA_SPEC_SET)
        mock_client.get_order.return_value = {
            "id": "alp-linc-001",
            "status": "filled",
            "filled_avg_price": "50.0",
            "filled_qty": "10.0",  # String float
            "legs": [],
        }
        mock_client.get_order_by_client_id.return_value = None
        mock_client.place_order.return_value = {"id": "alp-stop-001"}

        result = _recover_untracked_positions(
            [], [{"symbol": "LINC", "qty": "10"}], mock_client, db, "2026-02-24"
        )

        assert len(result) == 1
        assert result[0]["actual_shares"] == 10

    def test_recover_skips_zero_filled_qty(self, db):
        """filled_qty=0 → skip recovery, update_order_status NOT called."""
        db.add_order(
            client_order_id="2026-02-23_LINC_entry_buy",
            ticker="LINC",
            side="buy",
            intent="entry",
            trade_date="2026-02-23",
            qty=10,
            alpaca_order_id="alp-linc-001",
            planned_stop_price=45.0,
        )

        mock_client = MagicMock(spec_set=_ALPACA_SPEC_SET)
        mock_client.get_order.return_value = {
            "id": "alp-linc-001",
            "status": "filled",
            "filled_avg_price": "50.0",
            "filled_qty": "0",
            "legs": [],
        }

        result = _recover_untracked_positions(
            [], [{"symbol": "LINC", "qty": "10"}], mock_client, db, "2026-02-24"
        )

        # No recovery
        assert result == []
        # Order status should NOT have been updated
        order = db.get_order_by_client_id("2026-02-23_LINC_entry_buy")
        assert order["status"] == "pending"

    def test_recover_skips_invalid_fill_price(self, db):
        """filled_avg_price='N/A' → skip recovery, update_order_status NOT called."""
        db.add_order(
            client_order_id="2026-02-23_LINC_entry_buy",
            ticker="LINC",
            side="buy",
            intent="entry",
            trade_date="2026-02-23",
            qty=10,
            alpaca_order_id="alp-linc-001",
            planned_stop_price=45.0,
        )

        mock_client = MagicMock(spec_set=_ALPACA_SPEC_SET)
        mock_client.get_order.return_value = {
            "id": "alp-linc-001",
            "status": "filled",
            "filled_avg_price": "N/A",
            "filled_qty": "10",
            "legs": [],
        }

        result = _recover_untracked_positions(
            [], [{"symbol": "LINC", "qty": "10"}], mock_client, db, "2026-02-24"
        )

        # No recovery
        assert result == []
        # Order status should NOT have been updated
        order = db.get_order_by_client_id("2026-02-23_LINC_entry_buy")
        assert order["status"] == "pending"

    # -- M4: planned_stop=None → CRITICAL log and kill switch -----------------

    def test_recover_null_planned_stop_logs_critical(self, db, alert):
        """planned_stop=None → CRITICAL log, kill switch ON, position recorded."""
        db.add_order(
            client_order_id="2026-02-23_LINC_entry_buy",
            ticker="LINC",
            side="buy",
            intent="entry",
            trade_date="2026-02-23",
            qty=10,
            alpaca_order_id="alp-linc-001",
            planned_stop_price=None,  # No planned stop
        )

        mock_client = MagicMock(spec_set=_ALPACA_SPEC_SET)
        mock_client.get_order.return_value = {
            "id": "alp-linc-001",
            "status": "filled",
            "filled_avg_price": "50.0",
            "filled_qty": "10",
            "legs": [],
        }
        mock_client.get_order_by_client_id.return_value = None

        with patch("live.signal_generator.logger") as mock_logger:
            result = _recover_untracked_positions(
                [], [{"symbol": "LINC", "qty": "10"}], mock_client, db, "2026-02-24"
            )

        # Position must be recorded
        assert len(result) == 1
        assert result[0]["ticker"] == "LINC"
        # No stop should be placed
        mock_client.place_order.assert_not_called()
        alert.assert_called_once()
        assert db.is_kill_switch_on() is True
        # CRITICAL log emitted
        critical_calls = [c for c in mock_logger.critical.call_args_list if "UNPROTECTED" in str(c)]
        assert len(critical_calls) >= 1


# ---------------------------------------------------------------------------
# Strict JSON parse tests
# ---------------------------------------------------------------------------


def _write_json_file(tmp_dir, data, report_date="2026-02-19"):
    """Write a JSON candidates file and return the path."""
    path = os.path.join(tmp_dir, f"earnings_trade_candidates_{report_date}.json")
    with open(path, "w") as f:
        if isinstance(data, str):
            f.write(data)
        else:
            json.dump(data, f)
    return path


class TestStrictParseJson:
    """Tests for _strict_parse_json."""

    def test_invalid_json_raises(self, tmp_path):
        path = _write_json_file(str(tmp_path), "not json {{{")
        with pytest.raises(PriceValidationError, match="Invalid JSON"):
            _strict_parse_json(path)

    def test_root_not_dict_raises(self, tmp_path):
        path = _write_json_file(str(tmp_path), [1, 2, 3])
        with pytest.raises(PriceValidationError, match="not a dict"):
            _strict_parse_json(path)

    def test_no_candidates_key_raises(self, tmp_path):
        path = _write_json_file(str(tmp_path), {"report_date": "2026-02-19"})
        with pytest.raises(PriceValidationError, match="No 'candidates' list"):
            _strict_parse_json(path)

    def test_dropped_rows_raises(self, tmp_path):
        # One valid, one missing required fields -> dropped
        data = {
            "report_date": "2026-02-19",
            "candidates": [
                {"ticker": "AAPL", "grade": "A", "score": 90, "price": 100.0},
                {"bad_field": "no_ticker"},
            ],
        }
        path = _write_json_file(str(tmp_path), data)
        with pytest.raises(PriceValidationError, match="Dropped 1/2"):
            _strict_parse_json(path)


# ---------------------------------------------------------------------------
# qty guard tests
# ---------------------------------------------------------------------------


def _simple_price_fetcher():
    """Create a FakePriceFetcher with uptrending bars (no trailing stop trigger)."""
    bars = _build_weekly_bars(
        [
            ("2025-09-08", 100),
            ("2025-09-15", 105),
            ("2025-09-22", 110),
            ("2025-09-29", 115),
            ("2025-10-06", 120),
            ("2025-10-13", 125),
            ("2025-10-20", 130),
            ("2025-10-27", 135),
            ("2025-11-03", 140),
            ("2025-11-10", 145),
            ("2025-11-17", 150),
            ("2025-11-24", 155),
            ("2025-12-01", 160),
            ("2025-12-08", 165),
            ("2025-12-15", 170),
            ("2025-12-22", 175),
            ("2026-01-05", 180),
            ("2026-01-12", 185),
            ("2026-01-19", 190),
            ("2026-01-26", 195),
            ("2026-02-02", 200),
            ("2026-02-09", 205),
            ("2026-02-16", 210),
        ]
    )
    return FakePriceFetcher({"DEFAULT": bars})


class TestQtyGuard:
    """Tests for qty=0 guard across all entry paths."""

    @pytest.fixture
    def db(self):
        return StateDB(":memory:")

    @pytest.fixture
    def config(self):
        return LiveConfig(max_positions=3, daily_entry_limit=10)

    @pytest.fixture
    def price_fetcher(self):
        return _simple_price_fetcher()

    def test_ema_entry_skipped_when_qty_zero(self, db, config, price_fetcher):
        """Candidate with price > position_size results in qty=0 and is skipped."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            # price=99999 -> qty = int(10000/99999) = 0
            report = _write_fake_report(
                tmp_dir,
                report_date="2026-02-19",
                candidates=[("EXPENSIVE", 90, "A", 99999.0)],
            )
            result = generate_signals(
                config=config,
                state_db=db,
                alpaca_client=None,
                price_fetcher=price_fetcher,
                report_file=report,
                output_dir=os.path.join(tmp_dir, "signals"),
                trade_date="2026-02-19",
                run_id="test-qty-zero",
            )

        ema = result["execution"]
        assert len(ema["entries"]) == 0
        qty_zero_skipped = [s for s in ema["skipped"] if s.get("reason") == "qty_zero"]
        assert len(qty_zero_skipped) == 1
        assert qty_zero_skipped[0]["ticker"] == "EXPENSIVE"

    def test_ema_rotation_cancelled_when_qty_zero(self, db, config, price_fetcher):
        """Rotation with qty=0 candidate should not exit the weakest position."""
        config = LiveConfig(max_positions=1, daily_entry_limit=10, rotation=True)

        with tempfile.TemporaryDirectory() as tmp_dir:
            # Existing position (weakest)
            _add_db_position(db, "OLD", score=30, entry_price=50.0, shares=200)

            # New candidate with absurd price -> qty=0
            report = _write_fake_report(
                tmp_dir,
                report_date="2026-02-19",
                candidates=[("EXPENSIVE", 95, "A", 99999.0)],
            )
            # Need alpaca positions for rotation logic
            mock_alpaca = _mock_alpaca_client(
                positions=[
                    {
                        "symbol": "OLD",
                        "qty": "200",
                        "unrealized_pl": "-100.0",
                    }
                ]
            )

            result = generate_signals(
                config=config,
                state_db=db,
                alpaca_client=mock_alpaca,
                price_fetcher=price_fetcher,
                report_file=report,
                output_dir=os.path.join(tmp_dir, "signals"),
                trade_date="2026-02-19",
                run_id="test-rot-qty-zero",
                force=True,
            )

        ema = result["execution"]
        # No rotation should have happened
        assert len(ema["entries"]) == 0
        # OLD should NOT have been exited
        rotated_exits = [e for e in ema["exits"] if e.get("reason") == "rotated_out"]
        assert len(rotated_exits) == 0

    def test_shadow_entry_skipped_when_qty_zero(self, db, config, price_fetcher):
        """Shadow path: candidate with price > position_size is skipped."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            report = _write_fake_report(
                tmp_dir,
                report_date="2026-02-19",
                candidates=[("EXPENSIVE", 90, "A", 99999.0)],
            )
            result = generate_signals(
                config=config,
                state_db=db,
                alpaca_client=None,
                price_fetcher=price_fetcher,
                report_file=report,
                output_dir=os.path.join(tmp_dir, "signals"),
                trade_date="2026-02-19",
                run_id="test-shadow-qty-zero",
            )

        nwl = result["shadow"]
        assert len(nwl["entries"]) == 0
        qty_zero_skipped = [s for s in nwl["skipped"] if s.get("reason") == "qty_zero"]
        assert len(qty_zero_skipped) == 1

    def test_shadow_rotation_cancelled_when_qty_zero(self, db, config, price_fetcher):
        """Shadow rotation with qty=0 candidate should not exit the weakest."""
        config = LiveConfig(max_positions=1, daily_entry_limit=10, rotation=True)

        with tempfile.TemporaryDirectory() as tmp_dir:
            # Add shadow position
            db.add_shadow_position(
                strategy="nwl_p4",
                ticker="OLD",
                entry_date="2026-02-10",
                entry_price=50.0,
                shares=200,
                invested=10000.0,
                stop_price=45.0,
                report_date="2026-02-10",
                score=30,
                grade="C",
            )

            report = _write_fake_report(
                tmp_dir,
                report_date="2026-02-19",
                candidates=[("EXPENSIVE", 95, "A", 99999.0)],
            )
            result = generate_signals(
                config=config,
                state_db=db,
                alpaca_client=None,
                price_fetcher=price_fetcher,
                report_file=report,
                output_dir=os.path.join(tmp_dir, "signals"),
                trade_date="2026-02-19",
                run_id="test-shadow-rot-qty-zero",
                dry_run=True,
            )

        nwl = result["shadow"]
        assert len(nwl["entries"]) == 0
        rotated_exits = [e for e in nwl["exits"] if e.get("reason") == "rotated_out"]
        assert len(rotated_exits) == 0


# ---------------------------------------------------------------------------
# Fail-closed integration tests
# ---------------------------------------------------------------------------


class TestFailClosedIntegration:
    """Integration tests for fail-closed behavior."""

    @pytest.fixture
    def db(self):
        return StateDB(":memory:")

    @pytest.fixture
    def config(self):
        return LiveConfig(max_positions=3, daily_entry_limit=10)

    @pytest.fixture
    def price_fetcher(self):
        return _simple_price_fetcher()

    def test_json_broken_exits_continue(self, db, config, price_fetcher):
        """Broken JSON -> entry=0, exit continues, HTML parser not called for fallback."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            report = _write_fake_report(
                tmp_dir,
                report_date="2026-02-19",
                candidates=[("CRDO", 92, "A", 80.0)],
            )
            # Write broken JSON
            json_path = os.path.join(tmp_dir, "earnings_trade_candidates_2026-02-19.json")
            with open(json_path, "w") as f:
                f.write("{invalid json")

            result = generate_signals(
                config=config,
                state_db=db,
                alpaca_client=None,
                price_fetcher=price_fetcher,
                report_file=report,
                output_dir=os.path.join(tmp_dir, "signals"),
                trade_date="2026-02-19",
                run_id="test-broken-json",
            )

        ema = result["execution"]
        assert ema["price_validation_failed"] is True
        assert len(ema["entries"]) == 0
        # Exits structure should still be present (empty since no positions)
        assert isinstance(ema["exits"], list)

    def test_validation_failed_flag_in_both_signals(self, db, config, price_fetcher):
        """price_validation_failed=True appears in both execution and shadow signals."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            report = _write_fake_report(
                tmp_dir,
                report_date="2026-02-19",
                candidates=[("CRDO", 92, "A", 80.0)],
            )
            # Write broken JSON to trigger validation failure
            json_path = os.path.join(tmp_dir, "earnings_trade_candidates_2026-02-19.json")
            with open(json_path, "w") as f:
                f.write("[]")  # root is list, not dict

            result = generate_signals(
                config=config,
                state_db=db,
                alpaca_client=None,
                price_fetcher=price_fetcher,
                report_file=report,
                output_dir=os.path.join(tmp_dir, "signals"),
                trade_date="2026-02-19",
                run_id="test-flag-both",
            )

        assert result["execution"]["price_validation_failed"] is True
        assert result["shadow"]["price_validation_failed"] is True


class TestConfigureLogging:
    """Verbose mode must keep urllib3 request URLs out of the logs.

    FMP takes its API key as a query parameter, so urllib3's DEBUG line
    "GET /stable/...?apikey=..." would write the key to logs/.
    """

    @pytest.fixture(autouse=True)
    def _restore_levels(self):
        root = logging.getLogger()
        urllib3_logger = logging.getLogger("urllib3")
        saved = (root.level, urllib3_logger.level)
        yield
        root.setLevel(saved[0])
        urllib3_logger.setLevel(saved[1])

    def test_verbose_enables_debug_for_app_loggers(self):
        _configure_logging(verbose=True)
        assert logging.getLogger("live.signal_generator").isEnabledFor(logging.DEBUG)

    def test_verbose_keeps_urllib3_request_lines_out(self):
        _configure_logging(verbose=True)
        assert not logging.getLogger("urllib3.connectionpool").isEnabledFor(logging.DEBUG)

    def test_non_verbose_uses_info(self):
        _configure_logging(verbose=False)
        assert not logging.getLogger("live.signal_generator").isEnabledFor(logging.DEBUG)
        assert logging.getLogger("live.signal_generator").isEnabledFor(logging.INFO)


def test_shadow_uses_report_price_and_manifest_ranges(tmp_path, db, price_fetcher):
    config = LiveConfig(min_score=85, max_score=95, min_gap=2, max_gap=6, daily_entry_limit=10)
    report = _write_fake_report(
        str(tmp_path),
        candidates=[
            ("DELL", 85, "A", 423.01, 2),
            ("LOW", 84, "A", 100, 4),
            ("HIGH", 95, "A", 100, 4),
            ("SMALL", 90, "A", 100, 1),
            ("BIG", 90, "A", 100, 6),
        ],
    )
    signals = generate_signals(
        config, db, None, price_fetcher, report, str(tmp_path / "signals"), "2026-02-17", "bounds"
    )
    for role in ("execution", "shadow"):
        assert [en["ticker"] for en in signals[role]["entries"]] == ["DELL"]
    (position,) = db.get_shadow_positions(config.shadow_strategy_id)
    assert position["entry_price"] == 423.01
    assert position["shares"] == 23
    assert position["invested"] == pytest.approx(423.01 * 23)


@pytest.mark.parametrize("bad_date", [20260219, None, "2026-02-30", "2026-02-18", "2026-2-19"])
def test_reject_invalid_or_wrong_date_before_vix(tmp_path, bad_date):
    path = _write_json_file(str(tmp_path), {"report_date": bad_date, "candidates": []})
    with pytest.raises(PriceValidationError, match="report_date"):
        _strict_parse_json(path)
