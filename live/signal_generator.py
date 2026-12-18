#!/usr/bin/env python3
"""Signal generator for live paper trading.

CLI module (python -m live.signal_generator) that generates trade signal
JSON files from earnings HTML reports. Handles the primary execution path
and the nwl_p4 shadow tracking path.
"""

import argparse
import json
import logging
import math
import os
import re
import sys
import uuid
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List

from backtest.entry_filter import (
    EXCLUDE_PRICE_MAX,
    EXCLUDE_PRICE_MIN,
    RISK_GAP_THRESHOLD,
    RISK_SCORE_THRESHOLD,
    apply_entry_quality_filter,
)
from backtest.html_parser import TradeCandidate  # dataclass shared; runtime parser unused
from backtest.json_parser import TICKER_RE as _TICKER_RE
from backtest.json_parser import VALID_GRADES, parse_candidates_json
from backtest.price_fetcher import PriceFetcherProtocol
from backtest.report_screening import ScreeningUnavailableError, validate_screening
from backtest.trade_simulator import SkippedTrade
from backtest.vix_filter import (
    VIX_LOOKBACK_DAYS,
    VIX_THRESHOLD_DEFAULT,
    apply_vix_filter,
    fetch_vix_data,
)
from live.alpaca_client import AlpacaClient
from live.config import CANONICAL_MANIFEST_PATH, ET, LiveConfig, resolve_api_key
from live.state_db import TERMINAL_STATUSES, StateDB
from live.trailing_stop_checker import TrailingStopChecker

logger = logging.getLogger(__name__)

GRADE_ORDER = {"A": 0, "B": 1, "C": 2, "D": 3}


class PriceValidationError(Exception):
    """Raised when JSON candidates fail strict schema validation."""


class KillSwitchError(Exception):
    """Raised when the kill switch is engaged."""


class ReconciliationError(Exception):
    """Raised when position reconciliation fails."""


DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")


def _derive_json_path(html_path: str) -> str | None:
    """Derive JSON candidates path from HTML report path.

    e.g. reports/earnings_trade_analysis_2026-02-19.html
      -> reports/earnings_trade_candidates_2026-02-19.json
    """
    m = DATE_RE.search(os.path.basename(html_path))
    if not m:
        return None
    date_str = m.group(1)
    dirname = os.path.dirname(html_path)
    return os.path.join(dirname, f"earnings_trade_candidates_{date_str}.json")


def _skipped_trades_to_dicts(
    pre_skipped: List[SkippedTrade] | None,
) -> List[Dict[str, Any]]:
    """Convert SkippedTrade records into the dict shape used in signal JSON.

    Shared by execution and shadow paths so both trees record filter rejections
    identically.
    """
    if not pre_skipped:
        return []
    return [
        {"ticker": s.ticker, "reason": s.skip_reason, "score": s.score or 0} for s in pre_skipped
    ]


def _filter_candidates(candidates: List[TradeCandidate], min_grade: str) -> List[TradeCandidate]:
    """Filter candidates by minimum grade and sort by score descending."""
    min_rank = GRADE_ORDER.get(min_grade, 3)
    filtered = [
        c for c in candidates if c.grade is not None and GRADE_ORDER.get(c.grade, 99) <= min_rank
    ]
    filtered.sort(key=lambda c: c.score if c.score is not None else 0, reverse=True)
    return filtered


def _parse_iso_date(value: Any) -> str | None:
    """Parse Alpaca ISO timestamp to YYYY-MM-DD; return None on failure.

    Accepts variants with/without timezone (e.g., '2026-04-29T15:45:46Z',
    '2026-02-16T15:30:00-05:00'). Both Python's fromisoformat (3.11+) and a
    naive prefix slice are tried.
    """
    if not value:
        return None
    s = str(value)
    try:
        # Python 3.11+ accepts trailing Z; older versions need replacement
        return datetime.fromisoformat(s.replace("Z", "+00:00")).strftime("%Y-%m-%d")
    except (TypeError, ValueError):
        if len(s) >= 10:
            return s[:10]
        return None


def _close_from_fill(
    pos: Dict[str, Any],
    fill_price: float,
    filled_qty_raw: Any,
    filled_at: Any,
    state_db: StateDB,
    trade_date: str,
    exit_reason: str,
) -> None:
    """Persist a position close using fill data; encapsulates the math."""
    exit_date = _parse_iso_date(filled_at) or trade_date

    try:
        qty = int(float(filled_qty_raw)) if filled_qty_raw is not None else 0
    except (TypeError, ValueError):
        qty = 0
    if qty <= 0:
        qty = pos.get("actual_shares", 0)

    entry_price = pos.get("entry_price", 0)
    pnl = round((fill_price - entry_price) * qty, 2)
    return_pct = round(((fill_price / entry_price) - 1) * 100, 2) if entry_price else 0.0

    state_db.close_position(
        pos["position_id"],
        exit_date,
        fill_price,
        exit_reason,
        pnl,
        return_pct,
    )
    logger.info(
        "Sync closed %s [%s]: fill_price=%.2f, pnl=%.2f, return_pct=%.2f%%",
        pos["ticker"],
        exit_reason,
        fill_price,
        pnl,
        return_pct,
    )


def _find_post_entry_sell_fill(
    alpaca_client: AlpacaClient,
    ticker: str,
    entry_date: str,
) -> Dict[str, Any] | None:
    """Return the most recent filled sell order for ticker after entry_date.

    Used as a fallback when the recorded stop order didn't fill (canceled,
    expired, or never placed) but Alpaca shows the position as gone — meaning
    a different sell (manual close, close_all_positions, broker-side action)
    cleared it. Orders with no filled_avg_price or filled on/before
    entry_date are ignored.
    """
    try:
        orders = alpaca_client.list_orders(
            status="closed", symbols=ticker, limit=100, direction="desc"
        )
    except Exception as e:
        logger.warning("Sync fallback skip %s: list_orders failed: %s", ticker, e)
        return None

    for order in orders or []:
        if order.get("side") != "sell":
            continue
        if order.get("status") != "filled":
            continue
        filled_at = order.get("filled_at")
        fill_date = _parse_iso_date(filled_at)
        if not fill_date or fill_date <= entry_date:
            continue
        if order.get("filled_avg_price") is None:
            continue
        return order
    return None


def _sync_positions_from_alpaca(
    db_positions: List[Dict[str, Any]],
    alpaca_positions: List[Dict[str, Any]],
    alpaca_client: AlpacaClient,
    state_db: StateDB,
    trade_date: str,
) -> int:
    """Sync DB with Alpaca for positions that no longer exist on Alpaca.

    Resolution priority:
      1. Recorded stop_order_id is filled -> close with reason=stop_filled_sync.
      2. Stop is canceled/expired or absent, but a sell-side fill is found
         in Alpaca history after entry_date -> close with reason=manual_sell_sync.
      3. Otherwise skip; _reconcile_positions will surface the mismatch.

    Returns count of positions auto-closed.
    """
    alpaca_tickers = {p["symbol"] for p in alpaca_positions}
    synced_count = 0

    for pos in db_positions:
        ticker = pos["ticker"]
        if ticker in alpaca_tickers:
            continue

        # --- Path 1: recorded stop fill ----------------------------------
        stop_order_id = pos.get("stop_order_id")
        stop_order: Dict[str, Any] | None = None
        if stop_order_id:
            try:
                stop_order = alpaca_client.get_order(stop_order_id)
            except Exception:
                logger.warning(
                    "Sync stop lookup failed %s for %s; trying fallback",
                    stop_order_id,
                    ticker,
                )
                stop_order = None

        if stop_order and stop_order.get("status") == "filled":
            filled_avg_price = stop_order.get("filled_avg_price")
            try:
                fill_price = float(filled_avg_price) if filled_avg_price is not None else None
            except (TypeError, ValueError):
                logger.warning(
                    "Sync skip %s: invalid filled_avg_price=%s", ticker, filled_avg_price
                )
                continue
            if fill_price is None:
                logger.warning("Sync skip %s: no filled_avg_price on stop fill", ticker)
                continue

            _close_from_fill(
                pos,
                fill_price,
                stop_order.get("filled_qty", 0),
                stop_order.get("filled_at"),
                state_db,
                trade_date,
                "stop_filled_sync",
            )
            synced_count += 1
            continue

        # --- Path 2: fallback to most recent post-entry sell fill --------
        if stop_order is not None:
            logger.info(
                "Sync fallback %s: stop status=%s, searching sell history",
                ticker,
                stop_order.get("status"),
            )
        elif not stop_order_id:
            logger.info("Sync fallback %s: no stop_order_id, searching sell history", ticker)

        fallback = _find_post_entry_sell_fill(alpaca_client, ticker, pos.get("entry_date", ""))
        if not fallback:
            logger.warning(
                "Sync skip %s: no post-entry sell fill found (entry_date=%s)",
                ticker,
                pos.get("entry_date"),
            )
            continue

        try:
            fb_price = float(fallback["filled_avg_price"])
        except (TypeError, ValueError, KeyError):
            logger.warning(
                "Sync skip %s: fallback fill has invalid price %s",
                ticker,
                fallback.get("filled_avg_price"),
            )
            continue

        _close_from_fill(
            pos,
            fb_price,
            fallback.get("filled_qty", 0),
            fallback.get("filled_at"),
            state_db,
            trade_date,
            "manual_sell_sync",
        )
        synced_count += 1

    return synced_count


def _recover_untracked_positions(
    db_positions: List[Dict[str, Any]],
    alpaca_positions: List[Dict[str, Any]],
    alpaca_client: AlpacaClient,
    state_db: StateDB,
    trade_date: str,
) -> List[Dict[str, Any]]:
    """Recover positions in Alpaca but not in DB.

    Searches pending entry orders by ticker (date-agnostic),
    checks fill status, avoids stop double-placement via 3-step check,
    then creates position records.
    Returns refreshed db_positions if any recovery occurred.
    """
    db_tickers = {p["ticker"] for p in db_positions}
    alpaca_by_ticker = {p["symbol"]: p for p in alpaca_positions}
    untracked = set(alpaca_by_ticker) - db_tickers

    if not untracked:
        return db_positions

    from live.executor import halt_and_alert

    pending_entries = state_db.get_pending_orders(
        trade_date, "entry", "buy", include_prior_entries=True
    )
    recovered = 0
    for ticker in sorted(untracked):
        entries = [row for row in pending_entries if row["ticker"] == ticker]
        if not entries:
            logger.warning("Recovery skip %s: no pending entry order found in DB", ticker)
            continue

        # Only the executor poll can resume an interrupted stop submission.
        # Never allocate one broker holding to multiple outstanding buys.
        pending_order = entries[0]
        alpaca_order_id = pending_order.get("alpaca_order_id")
        if (
            len(entries) != 1
            or pending_order["status"] == "protection_pending"
            or not alpaca_order_id
        ):
            halt_and_alert(
                state_db,
                ticker,
                RuntimeError("Entry requires executor poll before stop recovery"),
                pending_order["filled_qty"] or 0,
                pending_order["fill_price"] or 0,
                pending_order["qty"],
            )
            continue

        # Check fill status on Alpaca
        try:
            order_detail = alpaca_client.get_order(alpaca_order_id)
            if not isinstance(order_detail, dict) or not order_detail.get("status"):
                raise ValueError("Missing entry order status")
        except Exception as e:
            halt_and_alert(state_db, ticker, e, 0, 0, pending_order["qty"])
            continue

        if order_detail.get("status") != "filled":
            logger.info(
                "Recovery skip %s: order status=%s (not filled)",
                ticker,
                order_detail.get("status"),
            )
            continue

        # Some or all of this fill may have been sold before recovery.
        filled_qty = pending_order["qty"]
        holding = alpaca_by_ticker[ticker]
        try:
            fill_price = float(order_detail.get("filled_avg_price", 0))
            if (
                not math.isfinite(fill_price)
                or fill_price <= 0
                or filled_qty <= 0
                or order_detail.get("id", alpaca_order_id) != alpaca_order_id
                or order_detail.get("symbol", ticker) != ticker
                or order_detail.get("side", "buy") != "buy"
                or Decimal(str(order_detail.get("filled_qty"))) != filled_qty
                or sum(p["symbol"] == ticker for p in alpaca_positions) != 1
                or holding.get("side", "long") != "long"
                or Decimal(str(holding.get("qty"))) != filled_qty
            ):
                raise ValueError("Cannot match entry fill to current broker holding")
        except (InvalidOperation, TypeError, ValueError, OverflowError) as exc:
            halt_and_alert(state_db, ticker, exc, 0, 0, filled_qty)
            continue

        order_trade_date = pending_order["trade_date"]

        state_db.update_order_status(
            pending_order["order_id"],
            status="protection_pending",
            fill_price=fill_price,
            filled_qty=filled_qty,
            remaining_qty=0,
        )
        logger.info(
            "Recovery: protecting order %d for %s filled @ %.2f",
            pending_order["order_id"],
            ticker,
            fill_price,
        )

        # 3-step stop duplication check
        stop_order_id = None
        planned_stop = pending_order.get("planned_stop_price")
        stop_client_id = f"{order_trade_date}_{ticker}_stop_sell"
        skip_new_stop = False

        # Step 1: Check bracket order legs
        legs = order_detail.get("legs", [])
        if legs:
            leg = legs[0]
            if leg.get("status") not in TERMINAL_STATUSES:
                stop_order_id = leg["id"]
                logger.info("Recovery %s: reusing bracket stop leg %s", ticker, stop_order_id)

        # Step 2: Check DB for existing stop order, then verify on Alpaca
        if not stop_order_id:
            db_stop = state_db.get_order_by_client_id(stop_client_id)
            if db_stop and db_stop.get("status") not in TERMINAL_STATUSES:
                db_stop_alpaca_id = db_stop.get("alpaca_order_id")
                if db_stop_alpaca_id:
                    # Verify actual status on Alpaca (DB status may be stale)
                    try:
                        alpaca_stop_detail = alpaca_client.get_order(db_stop_alpaca_id)
                        actual_status = alpaca_stop_detail.get("status", "")
                        if actual_status not in TERMINAL_STATUSES:
                            stop_order_id = db_stop_alpaca_id
                            logger.info(
                                "Recovery %s: reusing DB stop order %s (verified: %s)",
                                ticker,
                                stop_order_id,
                                actual_status,
                            )
                        else:
                            logger.warning(
                                "Recovery %s: DB stop %s is stale (DB=%s, Alpaca=%s), skipping",
                                ticker,
                                db_stop_alpaca_id,
                                db_stop.get("status"),
                                actual_status,
                            )
                    except Exception as e:
                        logger.warning(
                            "Recovery %s: failed to verify DB stop %s on Alpaca: %s, skipping",
                            ticker,
                            db_stop_alpaca_id,
                            e,
                        )
                else:
                    # No alpaca_order_id — cannot verify, treat as unreliable
                    logger.warning(
                        "Recovery %s: DB stop has no alpaca_order_id, skipping",
                        ticker,
                    )

        # Step 3: Check Alpaca for existing stop order
        if not stop_order_id:
            try:
                alpaca_stop = alpaca_client.get_order_by_client_id(stop_client_id)
                if alpaca_stop and alpaca_stop.get("status") not in TERMINAL_STATUSES:
                    stop_order_id = alpaca_stop["id"]
                    logger.info(
                        "Recovery %s: reusing Alpaca stop order %s",
                        ticker,
                        stop_order_id,
                    )
            except Exception as e:
                logger.warning(
                    "Recovery %s: Alpaca stop lookup failed: %s — skipping new stop placement",
                    ticker,
                    e,
                )
                skip_new_stop = True

        # Place new GTC stop if none found
        if not stop_order_id and planned_stop and not skip_new_stop:
            # Check if client_order_id already used in DB
            existing = state_db.get_order_by_client_id(stop_client_id)
            if existing:
                stop_client_id = f"{order_trade_date}_{ticker}_stop_sell_recovery"
            try:
                stop_resp = alpaca_client.place_order(
                    symbol=ticker,
                    qty=filled_qty,
                    side="sell",
                    type="stop",
                    time_in_force="gtc",
                    stop_price=planned_stop,
                    client_order_id=stop_client_id,
                )
                stop_order_id = stop_resp["id"]
                state_db.add_order(
                    client_order_id=stop_client_id,
                    ticker=ticker,
                    side="sell",
                    intent="stop",
                    trade_date=order_trade_date,
                    qty=filled_qty,
                    alpaca_order_id=stop_order_id,
                )
                logger.info(
                    "Recovery %s: placed GTC stop %s @ %.2f",
                    ticker,
                    stop_order_id,
                    planned_stop,
                )
            except Exception as e:
                logger.critical("Recovery %s: FAILED to place stop: %s", ticker, e)

        # M4: planned_stop=None warning
        if planned_stop is None:
            logger.critical(
                "Recovery %s: UNPROTECTED — no planned_stop_price, no stop can be placed",
                ticker,
            )

        # M2: Idempotency — skip if position already exists
        existing_positions = state_db.get_open_positions()
        if any(
            p["ticker"] == ticker and p["entry_date"] == order_trade_date
            for p in existing_positions
        ):
            logger.info("Recovery %s: position already recorded, skipping", ticker)
            state_db.update_order_status(pending_order["order_id"], status="filled")
            recovered += 1
            continue

        # Record position
        state_db.add_position(
            ticker=ticker,
            entry_date=order_trade_date,
            entry_price=fill_price,
            target_shares=pending_order["qty"],
            actual_shares=filled_qty,
            invested=fill_price * filled_qty,
            stop_price=planned_stop or 0.0,
            stop_order_id=stop_order_id,
            score=None,
            grade=None,
            grade_source=None,
            report_date=None,
            company_name=None,
            gap_size=None,
        )

        # C1 + C2: Unprotected position → kill switch
        if not stop_order_id:
            logger.critical(
                "Recovery %s: UNPROTECTED — stop not confirmed. ACTIVATING KILL SWITCH",
                ticker,
            )
            halt_and_alert(
                state_db,
                ticker,
                RuntimeError("Recovery could not verify protection"),
                filled_qty,
                fill_price,
                pending_order["qty"],
            )

        state_db.update_order_status(pending_order["order_id"], status="filled")
        recovered += 1
        logger.info(
            "Recovery: created position for %s (%d shares @ %.2f, stop=%s)",
            ticker,
            filled_qty,
            fill_price,
            stop_order_id,
        )

    if recovered > 0:
        db_positions = state_db.get_open_positions()
        logger.info("Recovery complete: %d positions recovered", recovered)

    return db_positions


def _reconcile_positions(
    db_positions: List[Dict[str, Any]],
    alpaca_positions: List[Dict[str, Any]],
    force: bool,
) -> None:
    """Compare DB positions with Alpaca positions. Exit on mismatch unless forced.

    Checks both ticker presence and share quantity.
    """
    db_by_ticker = {p["ticker"]: p for p in db_positions}
    alpaca_by_ticker = {p["symbol"]: p for p in alpaca_positions}

    db_tickers = set(db_by_ticker)
    alpaca_tickers = set(alpaca_by_ticker)

    msg_parts: List[str] = []

    in_db_only = db_tickers - alpaca_tickers
    in_alpaca_only = alpaca_tickers - db_tickers
    if in_db_only:
        msg_parts.append(f"  In DB but not Alpaca: {sorted(in_db_only)}")
    if in_alpaca_only:
        msg_parts.append(f"  In Alpaca but not DB: {sorted(in_alpaca_only)}")

    # Check quantity mismatches for shared tickers
    for ticker in sorted(db_tickers & alpaca_tickers):
        db_qty = db_by_ticker[ticker].get("actual_shares", 0)
        alpaca_qty = int(alpaca_by_ticker[ticker].get("qty", 0))
        if db_qty != alpaca_qty:
            msg_parts.append(f"  Qty mismatch {ticker}: DB={db_qty}, Alpaca={alpaca_qty}")

    if not msg_parts:
        logger.info("Position reconciliation OK: %d positions match", len(db_tickers))
        return

    msg = "Position mismatch detected\n" + "\n".join(msg_parts)

    if not force:
        logger.error(msg)
        raise ReconciliationError(msg)
    else:
        logger.warning("%s\n  Continuing with --force", msg)


def _find_weakest_position(
    db_positions: List[Dict[str, Any]],
    alpaca_positions: List[Dict[str, Any]],
) -> Dict[str, Any] | None:
    """Find the position with the most negative unrealized P&L."""
    alpaca_by_ticker = {p["symbol"]: p for p in alpaca_positions}
    worst = None
    worst_pnl = 0.0
    for pos in db_positions:
        alp = alpaca_by_ticker.get(pos["ticker"])
        if alp is None:
            continue
        unrealized = float(alp.get("unrealized_pl", 0))
        if unrealized < worst_pnl:
            worst_pnl = unrealized
            worst = pos
    return worst


def _find_weakest_shadow(
    shadow_positions: List[Dict[str, Any]],
    config: LiveConfig,
) -> Dict[str, Any] | None:
    """Find the shadow position with the worst theoretical return."""
    worst = None
    worst_ret = 0.0
    for pos in shadow_positions:
        # Approximate return from entry price (no live data for shadow)
        ret = 0.0
        if pos.get("entry_price") and pos["entry_price"] > 0:
            # Use a simple heuristic: score-based ranking (lower score = weaker)
            score = pos.get("score") or 0
            ret = -(100 - score)  # Lower score -> more negative
        if ret < worst_ret:
            worst_ret = ret
            worst = pos
    return worst


def _calculate_qty(price: float, position_size: float) -> int:
    """Calculate number of shares for a given position size."""
    if price <= 0:
        return 0
    return int(position_size / price)


def _calculate_stop_price(price: float, stop_loss_pct: float) -> float:
    """Calculate stop price from entry price and stop loss percentage."""
    return round(price * (1 - stop_loss_pct / 100), 2)


def _has_daily_entry_capacity(config: LiveConfig, daily_entry_count: int) -> bool:
    """Return True when the manifest's optional daily entry cap still allows entries."""
    return config.daily_entry_limit is None or daily_entry_count < config.daily_entry_limit


def _remaining_daily_entries(config: LiveConfig, daily_entry_count: int) -> int | None:
    """Remaining entries for this run, or None when the backtest uses no daily cap."""
    if config.daily_entry_limit is None:
        return None
    return max(config.daily_entry_limit - daily_entry_count, 0)


def _within_bounds(value: float | None, minimum: float | None, maximum: float | None) -> bool:
    """Match the backtest's inclusive lower and exclusive upper bounds."""
    if minimum is None and maximum is None:
        return True
    return (
        value is not None
        and (minimum is None or value >= minimum)
        and (maximum is None or value < maximum)
    )


def _apply_configured_entry_quality_filter(
    candidates: List[TradeCandidate],
    config: LiveConfig,
) -> tuple[List[TradeCandidate], List[SkippedTrade]]:
    """Apply the entry-quality filter only when the manifest/config enables it."""
    if not config.entry_quality_filter:
        return candidates, []

    price_min = (
        config.exclude_price_min if config.exclude_price_min is not None else EXCLUDE_PRICE_MIN
    )
    price_max = (
        config.exclude_price_max if config.exclude_price_max is not None else EXCLUDE_PRICE_MAX
    )
    gap_threshold = (
        config.risk_gap_threshold if config.risk_gap_threshold is not None else RISK_GAP_THRESHOLD
    )
    score_threshold = (
        config.risk_score_threshold
        if config.risk_score_threshold is not None
        else RISK_SCORE_THRESHOLD
    )
    return apply_entry_quality_filter(
        candidates,
        price_min=price_min,
        price_max=price_max,
        gap_threshold=gap_threshold,
        score_threshold=score_threshold,
    )


def _apply_configured_vix_filter(
    candidates: List[TradeCandidate],
    config: LiveConfig,
    price_fetcher: PriceFetcherProtocol,
) -> tuple[List[TradeCandidate], List[SkippedTrade]]:
    """Apply the manifest-controlled VIX filter."""
    if not config.vix_filter or not candidates:
        return candidates, []

    report_dates = [datetime.strptime(c.report_date, "%Y-%m-%d") for c in candidates]
    vix_from = (min(report_dates) - timedelta(days=VIX_LOOKBACK_DAYS)).strftime("%Y-%m-%d")
    vix_to = (max(report_dates) + timedelta(days=VIX_LOOKBACK_DAYS)).strftime("%Y-%m-%d")
    vix_data = fetch_vix_data(price_fetcher, vix_from, vix_to)
    threshold = config.vix_threshold if config.vix_threshold is not None else VIX_THRESHOLD_DEFAULT
    return apply_vix_filter(candidates, vix_data, threshold)


def _strict_parse_json(json_path: str) -> List[TradeCandidate]:
    """Load JSON candidates with strict schema validation.

    Validates raw types and values before delegating to the loose parser,
    so that silent normalizations (e.g. "$AAPL" -> "AAPL", "a" -> "A",
    str-coerced numbers) are rejected. Also detects duplicate tickers.
    Raises PriceValidationError on any violation.
    """
    try:
        with open(json_path, encoding="utf-8") as f:
            data = json.load(f)
    except json.JSONDecodeError as e:
        raise PriceValidationError(f"Invalid JSON: {e}") from e
    except OSError as e:
        raise PriceValidationError(f"Cannot read JSON file: {e}") from e

    if not isinstance(data, dict):
        raise PriceValidationError(f"JSON root is not a dict: {type(data).__name__}")

    if "screening" in data:
        try:
            validate_screening(data, "earnings_trading_screener")
        except ScreeningUnavailableError as exc:
            raise PriceValidationError(str(exc)) from exc

    raw_candidates = data.get("candidates")
    if not isinstance(raw_candidates, list):
        raise PriceValidationError("No 'candidates' list in JSON")

    # Raw type AND raw value pre-validation. Catches anything the loose
    # parser would silently fix up.
    for i, entry in enumerate(raw_candidates):
        if not isinstance(entry, dict):
            raise PriceValidationError(f"candidate[{i}] is not an object")

        # String fields must be strings
        for field in ("ticker", "grade", "company_name"):
            if field in entry and not isinstance(entry[field], str):
                raise PriceValidationError(
                    f"candidate[{i}].{field} not string: {type(entry.get(field)).__name__}"
                )

        # Number fields: reject bool (isinstance(True, int) is True), require finite
        for field in ("score", "price"):
            v = entry.get(field)
            if v is None:
                continue
            if isinstance(v, bool) or not isinstance(v, int | float):
                raise PriceValidationError(f"candidate[{i}].{field} not number: {type(v).__name__}")
            if not math.isfinite(v):
                raise PriceValidationError(f"candidate[{i}].{field} not finite: {v}")

        # gap_size: optional, but if present must be finite number
        gs = entry.get("gap_size")
        if gs is not None:
            if isinstance(gs, bool) or not isinstance(gs, int | float):
                raise PriceValidationError(f"candidate[{i}].gap_size not number/null")
            if not math.isfinite(gs):
                raise PriceValidationError(f"candidate[{i}].gap_size not finite: {gs}")

        # Ticker raw-value: must already be uppercase, no $ prefix, no whitespace
        t = entry.get("ticker")
        if isinstance(t, str):
            if t != t.strip() or t.startswith("$"):
                raise PriceValidationError(
                    f"candidate[{i}].ticker has whitespace or $ prefix: {t!r}"
                )
            if not _TICKER_RE.match(t):
                raise PriceValidationError(f"candidate[{i}].ticker does not match regex: {t!r}")

        # Grade raw-value: must already be one of A/B/C/D (no lowercase)
        g = entry.get("grade")
        if isinstance(g, str) and g not in VALID_GRADES:
            raise PriceValidationError(
                f"candidate[{i}].grade must be exactly one of {sorted(VALID_GRADES)}: {g!r}"
            )

    total_raw = len(raw_candidates)
    try:
        candidates = parse_candidates_json(json_path)
    except ScreeningUnavailableError as exc:
        raise PriceValidationError(str(exc)) from exc

    if len(candidates) < total_raw:
        dropped = total_raw - len(candidates)
        raise PriceValidationError(f"Dropped {dropped}/{total_raw} candidates during parse")

    # Duplicate ticker detection (loose parser does not collapse duplicates)
    tickers = [c.ticker for c in candidates]
    duplicates = sorted({t for t in tickers if tickers.count(t) > 1})
    if duplicates:
        raise PriceValidationError(f"Duplicate tickers in JSON: {duplicates}")

    return candidates


def generate_signals(
    config: LiveConfig,
    state_db: StateDB,
    alpaca_client: AlpacaClient | None,
    price_fetcher: PriceFetcherProtocol,
    report_file: str,
    output_dir: str,
    trade_date: str,
    run_id: str,
    force: bool = False,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Generate trade signals from an earnings report.

    Returns dict with keys 'execution' and 'shadow' signal dicts.
    """
    # 1. Kill switch check
    if state_db.is_kill_switch_on():
        logger.error("Kill switch is ON. Aborting signal generation.")
        raise KillSwitchError("Kill switch is ON")

    # 2. Parse report -- JSON is the single source of truth. No HTML fallback.
    json_path = _derive_json_path(report_file)
    candidates: List[TradeCandidate] = []
    price_validation_failed = False

    if not json_path or not os.path.exists(json_path):
        logger.critical("JSON candidates file missing: %s", json_path)
        logger.critical("Entry/rotation will be blocked. Exits will continue.")
        price_validation_failed = True
    else:
        try:
            candidates = _strict_parse_json(json_path)
            logger.info("Loaded %d validated candidates from JSON", len(candidates))
        except PriceValidationError as e:
            logger.critical("JSON SCHEMA VALIDATION FAILED: %s", e)
            logger.critical("Entry/rotation will be blocked. Exits will continue.")
            candidates = []  # block all entries
            price_validation_failed = True

    # 3. Filter by min_grade (skip if validation failed — candidates already empty)
    filter_skipped: List[SkippedTrade] = []
    if not price_validation_failed:
        candidates = _filter_candidates(candidates, config.min_grade)
        logger.info("After grade filter: %d candidates", len(candidates))

        candidates = [
            c
            for c in candidates
            if _within_bounds(c.score, config.min_score, config.max_score)
            and _within_bounds(c.gap_size, config.min_gap, config.max_gap)
        ]
        candidates, quality_skipped = _apply_configured_entry_quality_filter(candidates, config)
        if quality_skipped:
            logger.info(
                "Entry quality filter skipped %d: %s",
                len(quality_skipped),
                [(s.ticker, s.skip_reason) for s in quality_skipped],
            )
            filter_skipped.extend(quality_skipped)

        candidates, vix_skipped = _apply_configured_vix_filter(candidates, config, price_fetcher)
        if vix_skipped:
            logger.info(
                "VIX filter skipped %d: %s",
                len(vix_skipped),
                [(s.ticker, s.skip_reason) for s in vix_skipped],
            )
            filter_skipped.extend(vix_skipped)

    generated_at = datetime.now(ET).isoformat()

    # === primary execution path ===
    execution_signals = _generate_execution_signals(
        config,
        state_db,
        alpaca_client,
        price_fetcher,
        candidates,
        trade_date,
        run_id,
        generated_at,
        force,
        dry_run=dry_run,
        pre_skipped=filter_skipped,
    )

    # Add validation flag to signal dicts
    execution_signals["price_validation_failed"] = price_validation_failed

    execution_path = os.path.join(
        output_dir, f"trade_signals_{trade_date}_{config.primary_strategy_id}.json"
    )
    os.makedirs(output_dir, exist_ok=True)
    with open(execution_path, "w") as f:
        json.dump(execution_signals, f, indent=2)
    logger.info("Wrote primary execution signals to %s", execution_path)

    # === shadow path ===
    shadow_signals = _generate_shadow_signals(
        config,
        state_db,
        price_fetcher,
        candidates,
        trade_date,
        run_id,
        generated_at,
        dry_run,
        pre_skipped=filter_skipped,
    )

    # Add validation flag to shadow signals
    shadow_signals["price_validation_failed"] = price_validation_failed

    # Write shadow signal file
    shadow_path = os.path.join(
        output_dir, f"trade_signals_{trade_date}_{config.shadow_signal_label}.json"
    )
    with open(shadow_path, "w") as f:
        json.dump(shadow_signals, f, indent=2)
    logger.info("Wrote shadow signals to %s", shadow_path)

    # Store shadow signals in DB
    if not dry_run:
        state_db.add_shadow_signals(
            trade_date, config.shadow_strategy_id, json.dumps(shadow_signals)
        )

    return {"execution": execution_signals, "shadow": shadow_signals}


def _generate_execution_signals(
    config: LiveConfig,
    state_db: StateDB,
    alpaca_client: AlpacaClient | None,
    price_fetcher: PriceFetcherProtocol,
    candidates: List[TradeCandidate],
    trade_date: str,
    run_id: str,
    generated_at: str,
    force: bool,
    dry_run: bool = False,
    pre_skipped: List[SkippedTrade] | None = None,
) -> Dict[str, Any]:
    """Generate primary execution signals."""
    # 4. Get open positions
    db_positions = state_db.get_open_positions()

    # 5-6. Reconcile with Alpaca
    alpaca_positions: List[Dict[str, Any]] = []
    if alpaca_client is not None:
        alpaca_positions = alpaca_client.get_positions()

        # Auto-sync stop-filled positions (skip in dry_run)
        if not dry_run:
            synced = _sync_positions_from_alpaca(
                db_positions,
                alpaca_positions,
                alpaca_client,
                state_db,
                trade_date,
            )
            if synced > 0:
                db_positions = state_db.get_open_positions()

            # Recover positions in Alpaca but not in DB (date-agnostic search)
            db_positions = _recover_untracked_positions(
                db_positions,
                alpaca_positions,
                alpaca_client,
                state_db,
                trade_date,
            )

        _reconcile_positions(db_positions, alpaca_positions, force)

    # 7. Check trailing stops
    checker = TrailingStopChecker(
        price_fetcher,
        trailing_transition_weeks=config.trailing_transition_weeks,
        fmp_lookback_days=config.fmp_lookback_days,
    )
    exits: List[Dict[str, Any]] = []
    for pos in db_positions:
        result = checker.check_before_open(
            pos["ticker"],
            pos["entry_date"],
            trade_date,
            config.primary_trailing_stop,
            config.primary_trailing_period,
        )
        if result.should_exit:
            exits.append(
                {
                    "ticker": pos["ticker"],
                    "position_id": pos["position_id"],
                    "reason": "trend_break",
                    "qty": pos["actual_shares"],
                    "entry_price": pos["entry_price"],
                    "stop_order_id": pos.get("stop_order_id"),
                }
            )
            logger.info("Primary exit signal: %s (trend_break)", pos["ticker"])

    # 8. Rotation check
    exit_tickers = {e["ticker"] for e in exits}
    open_after_exits = len(db_positions) - len(exits)
    held_tickers = {p["ticker"] for p in db_positions}
    entries: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = _skipped_trades_to_dicts(pre_skipped)
    rotation_done = False
    daily_entry_count = 0

    if (
        config.rotation
        and len(db_positions) > 0
        and open_after_exits == config.max_positions
        and candidates
        and not rotation_done
        and _has_daily_entry_capacity(config, daily_entry_count)
    ):
        weakest = _find_weakest_position(db_positions, alpaca_positions)
        if weakest and weakest["ticker"] not in exit_tickers:
            best_candidate = None
            for c in candidates:
                if c.ticker not in held_tickers and c.ticker not in exit_tickers:
                    best_candidate = c
                    break

            if best_candidate:
                weakest_score = weakest.get("score") or 0
                candidate_score = best_candidate.score or 0
                alpaca_by_ticker = {p["symbol"]: p for p in alpaca_positions}
                weakest_alp = alpaca_by_ticker.get(weakest["ticker"], {})
                weakest_pnl = float(weakest_alp.get("unrealized_pl", 0))

                if candidate_score > weakest_score and weakest_pnl < 0:
                    price = best_candidate.price or 0
                    qty = _calculate_qty(price, config.position_size)
                    if qty <= 0:
                        logger.warning(
                            "Rotation skip %s: qty=0 (price=%.2f)",
                            best_candidate.ticker,
                            price,
                        )
                    else:
                        exits.append(
                            {
                                "ticker": weakest["ticker"],
                                "position_id": weakest["position_id"],
                                "reason": "rotated_out",
                                "qty": weakest["actual_shares"],
                                "entry_price": weakest["entry_price"],
                                "stop_order_id": weakest.get("stop_order_id"),
                            }
                        )
                        exit_tickers.add(weakest["ticker"])
                        stop_price = _calculate_stop_price(price, config.stop_loss_pct)
                        entries.append(
                            {
                                "ticker": best_candidate.ticker,
                                "side": "buy",
                                "qty": qty,
                                "score": candidate_score,
                                "grade": best_candidate.grade,
                                "report_date": best_candidate.report_date,
                                "company_name": best_candidate.company_name,
                                "report_price": price,
                                "stop_price": stop_price,
                            }
                        )
                        held_tickers.add(best_candidate.ticker)
                        rotation_done = True
                        daily_entry_count += 1
                        logger.info(
                            "Rotation: exit %s (score=%.1f, pnl=%.2f) -> enter %s (score=%.1f)",
                            weakest["ticker"],
                            weakest_score,
                            weakest_pnl,
                            best_candidate.ticker,
                            candidate_score,
                        )

    # 9. New entries
    open_count = len(db_positions)
    exit_count = len(exits)
    available_slots = config.max_positions - (open_count - exit_count + len(entries))
    remaining_daily = _remaining_daily_entries(config, daily_entry_count)
    entry_tickers = {e["ticker"] for e in entries}

    for c in candidates:
        if available_slots <= 0 or (remaining_daily is not None and remaining_daily <= 0):
            break
        if c.ticker in held_tickers:
            skipped.append({"ticker": c.ticker, "reason": "already_held", "score": c.score or 0})
            continue
        if c.ticker in exit_tickers or c.ticker in entry_tickers:
            continue
        price = c.price or 0
        qty = _calculate_qty(price, config.position_size)
        if qty <= 0:
            skipped.append({"ticker": c.ticker, "reason": "qty_zero", "score": c.score or 0})
            continue
        stop_price = _calculate_stop_price(price, config.stop_loss_pct)
        entries.append(
            {
                "ticker": c.ticker,
                "side": "buy",
                "qty": qty,
                "score": c.score or 0,
                "grade": c.grade,
                "report_date": c.report_date,
                "company_name": c.company_name,
                "report_price": price,
                "stop_price": stop_price,
            }
        )
        entry_tickers.add(c.ticker)
        available_slots -= 1
        if remaining_daily is not None:
            remaining_daily -= 1

    # Remaining candidates that didn't fit
    for c in candidates:
        if (
            c.ticker not in entry_tickers
            and c.ticker not in held_tickers
            and c.ticker not in exit_tickers
            and c.ticker not in {s["ticker"] for s in skipped}
        ):
            if remaining_daily is not None and remaining_daily <= 0 and available_slots > 0:
                skip_reason = "daily_limit"
            else:
                skip_reason = "capacity_full"
            skipped.append({"ticker": c.ticker, "reason": skip_reason, "score": c.score or 0})

    open_after = open_count - exit_count + len(entries)

    return {
        "trade_date": trade_date,
        "strategy": config.primary_strategy_id,
        "signal_role": "execution",
        "run_id": run_id,
        "generated_at": generated_at,
        "exits": exits,
        "entries": entries,
        "skipped": skipped,
        "summary": {
            "total_exits": len(exits),
            "total_entries": len(entries),
            "total_skipped": len(skipped),
            "open_positions_before": open_count,
            "open_positions_after": open_after,
            "daily_entry_limit": config.daily_entry_limit,
            "trailing_stop": config.primary_trailing_stop,
            "trailing_period": config.primary_trailing_period,
            "min_score": config.min_score,
            "max_score": config.max_score,
            "min_gap": config.min_gap,
            "max_gap": config.max_gap,
            "entry_quality_filter": config.entry_quality_filter,
            "exclude_price_min": config.exclude_price_min,
            "exclude_price_max": config.exclude_price_max,
            "risk_gap_threshold": config.risk_gap_threshold,
            "risk_score_threshold": config.risk_score_threshold,
            "vix_filter": config.vix_filter,
            "vix_threshold": config.vix_threshold,
        },
    }


def _generate_shadow_signals(
    config: LiveConfig,
    state_db: StateDB,
    price_fetcher: PriceFetcherProtocol,
    candidates: List[TradeCandidate],
    trade_date: str,
    run_id: str,
    generated_at: str,
    dry_run: bool,
    pre_skipped: List[SkippedTrade] | None = None,
) -> Dict[str, Any]:
    """Generate shadow tracking signals."""
    # 11. Get shadow positions
    shadow_positions = state_db.get_shadow_positions(config.shadow_strategy_id)

    # 12. Check trailing stops
    checker = TrailingStopChecker(
        price_fetcher,
        trailing_transition_weeks=config.trailing_transition_weeks,
        fmp_lookback_days=config.fmp_lookback_days,
    )
    shadow_exits: List[Dict[str, Any]] = []
    for pos in shadow_positions:
        result = checker.check_before_open(
            pos["ticker"],
            pos["entry_date"],
            trade_date,
            config.shadow_trailing_stop,
            config.shadow_trailing_period,
        )
        if result.should_exit:
            shadow_exits.append(
                {
                    "ticker": pos["ticker"],
                    "shadow_id": pos["shadow_id"],
                    "reason": "trend_break",
                    "qty": pos["shares"],
                    "entry_price": pos["entry_price"],
                    "last_close": result.last_close,
                }
            )
            logger.info("Shadow exit signal: %s (trend_break)", pos["ticker"])

    # 13. Shadow rotation
    exit_tickers = {e["ticker"] for e in shadow_exits}
    held_tickers = {p["ticker"] for p in shadow_positions}
    shadow_entries: List[Dict[str, Any]] = []
    shadow_skipped: List[Dict[str, Any]] = _skipped_trades_to_dicts(pre_skipped)
    daily_entry_count = 0
    open_after_exits = len(shadow_positions) - len(shadow_exits)

    if (
        config.rotation
        and len(shadow_positions) > 0
        and open_after_exits == config.max_positions
        and candidates
        and _has_daily_entry_capacity(config, daily_entry_count)
    ):
        weakest = _find_weakest_shadow(shadow_positions, config)
        if weakest and weakest["ticker"] not in exit_tickers:
            best_candidate = None
            for c in candidates:
                if c.ticker not in held_tickers and c.ticker not in exit_tickers:
                    best_candidate = c
                    break
            if best_candidate:
                weakest_score = weakest.get("score") or 0
                candidate_score = best_candidate.score or 0
                if candidate_score > weakest_score:
                    price = best_candidate.price or 0
                    qty = _calculate_qty(price, config.position_size)
                    if qty <= 0:
                        logger.warning("Shadow rotation skip %s: qty=0", best_candidate.ticker)
                    else:
                        shadow_exits.append(
                            {
                                "ticker": weakest["ticker"],
                                "shadow_id": weakest["shadow_id"],
                                "reason": "rotated_out",
                                "qty": weakest["shares"],
                                "entry_price": weakest["entry_price"],
                            }
                        )
                        exit_tickers.add(weakest["ticker"])
                        stop_price = _calculate_stop_price(price, config.stop_loss_pct)
                        shadow_entries.append(
                            {
                                "ticker": best_candidate.ticker,
                                "side": "buy",
                                "qty": qty,
                                "score": candidate_score,
                                "grade": best_candidate.grade,
                                "report_date": best_candidate.report_date,
                                "company_name": best_candidate.company_name,
                                "report_price": price,
                                "stop_price": stop_price,
                            }
                        )
                        held_tickers.add(best_candidate.ticker)
                        daily_entry_count += 1

    # 14. Shadow entries
    open_count = len(shadow_positions)
    exit_count = len(shadow_exits)
    available_slots = config.max_positions - (open_count - exit_count + len(shadow_entries))
    remaining_daily = _remaining_daily_entries(config, daily_entry_count)
    entry_tickers = {e["ticker"] for e in shadow_entries}

    for c in candidates:
        if available_slots <= 0 or (remaining_daily is not None and remaining_daily <= 0):
            break
        if c.ticker in held_tickers:
            shadow_skipped.append(
                {"ticker": c.ticker, "reason": "already_held", "score": c.score or 0}
            )
            continue
        if c.ticker in exit_tickers or c.ticker in entry_tickers:
            continue
        price = c.price or 0
        qty = _calculate_qty(price, config.position_size)
        if qty <= 0:
            shadow_skipped.append({"ticker": c.ticker, "reason": "qty_zero", "score": c.score or 0})
            continue
        stop_price = _calculate_stop_price(price, config.stop_loss_pct)
        shadow_entries.append(
            {
                "ticker": c.ticker,
                "side": "buy",
                "qty": qty,
                "score": c.score or 0,
                "grade": c.grade,
                "report_date": c.report_date,
                "company_name": c.company_name,
                "report_price": price,
                "stop_price": stop_price,
            }
        )
        entry_tickers.add(c.ticker)
        available_slots -= 1
        if remaining_daily is not None:
            remaining_daily -= 1

    # 15. Close shadow positions in DB
    if not dry_run:
        for ex in shadow_exits:
            entry_price = ex["entry_price"]
            # Use last_close from trailing stop check as theoretical exit price
            exit_price = ex.get("last_close") or entry_price
            shares = ex.get("qty", 0)
            pnl = round((exit_price - entry_price) * shares, 2)
            return_pct = round(((exit_price / entry_price) - 1) * 100, 2) if entry_price else 0.0
            state_db.close_shadow_position(
                shadow_id=ex["shadow_id"],
                exit_date=trade_date,
                exit_price=exit_price,
                exit_reason=ex["reason"],
                pnl=pnl,
                return_pct=return_pct,
            )

    # 16. Add shadow entries to DB
    if not dry_run:
        for en in shadow_entries:
            entry_price = en["report_price"]
            shares = en["qty"]
            invested = entry_price * shares
            state_db.add_shadow_position(
                strategy=config.shadow_strategy_id,
                ticker=en["ticker"],
                entry_date=trade_date,
                entry_price=entry_price,
                shares=shares,
                invested=invested,
                stop_price=en.get("stop_price", 0),
                report_date=en.get("report_date", trade_date),
                score=en.get("score"),
                grade=en.get("grade"),
            )

    # Remaining skipped
    for c in candidates:
        if (
            c.ticker not in entry_tickers
            and c.ticker not in held_tickers
            and c.ticker not in exit_tickers
            and c.ticker not in {s["ticker"] for s in shadow_skipped}
        ):
            if remaining_daily is not None and remaining_daily <= 0 and available_slots > 0:
                skip_reason = "daily_limit"
            else:
                skip_reason = "capacity_full"
            shadow_skipped.append(
                {"ticker": c.ticker, "reason": skip_reason, "score": c.score or 0}
            )

    open_after = open_count - exit_count + len(shadow_entries)

    return {
        "trade_date": trade_date,
        "strategy": config.shadow_strategy_id,
        "signal_role": "shadow",
        "run_id": run_id,
        "generated_at": generated_at,
        "exits": shadow_exits,
        "entries": shadow_entries,
        "skipped": shadow_skipped,
        "summary": {
            "total_exits": len(shadow_exits),
            "total_entries": len(shadow_entries),
            "total_skipped": len(shadow_skipped),
            "open_positions_before": open_count,
            "open_positions_after": open_after,
            "daily_entry_limit": config.daily_entry_limit,
            "trailing_stop": config.shadow_trailing_stop,
            "trailing_period": config.shadow_trailing_period,
            "min_score": config.min_score,
            "max_score": config.max_score,
            "min_gap": config.min_gap,
            "max_gap": config.max_gap,
            "entry_quality_filter": config.entry_quality_filter,
            "exclude_price_min": config.exclude_price_min,
            "exclude_price_max": config.exclude_price_max,
            "risk_gap_threshold": config.risk_gap_threshold,
            "risk_score_threshold": config.risk_score_threshold,
            "vix_filter": config.vix_filter,
            "vix_threshold": config.vix_threshold,
        },
    }


def _configure_logging(verbose: bool) -> None:
    """Configure root logging; verbose enables DEBUG for app loggers only.

    urllib3 stays at WARNING because its DEBUG request lines include the full
    URL, and FMP passes the API key as a query parameter.
    """
    logging.basicConfig(format="%(asctime)s %(levelname)-8s %(name)s - %(message)s")
    logging.getLogger().setLevel(logging.DEBUG if verbose else logging.INFO)
    logging.getLogger("urllib3").setLevel(logging.WARNING)


def main() -> None:
    """CLI entry point for signal generation."""
    parser = argparse.ArgumentParser(
        description="Generate trade signals from earnings HTML reports"
    )
    parser.add_argument("--report-file", required=True, help="Path to earnings HTML report file")
    parser.add_argument(
        "--output-dir",
        default="live/signals/",
        help="Directory for signal JSON files (default: live/signals/)",
    )
    parser.add_argument(
        "--state-db",
        default="live/state.db",
        help="Path to SQLite state DB (default: live/state.db)",
    )
    parser.add_argument(
        "--manifest",
        default=CANONICAL_MANIFEST_PATH,
        help=f"Path to run_manifest.json for config verification (default: {CANONICAL_MANIFEST_PATH})",
    )
    parser.add_argument(
        "--force", action="store_true", help="Continue despite DB/Alpaca position mismatch"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="No DB writes (shadow updates still execute)"
    )
    parser.add_argument(
        "--trade-date",
        default=None,
        help="Override trade date (YYYY-MM-DD). Default: derive from Alpaca clock or today.",
    )
    parser.add_argument(
        "--no-alpaca",
        action="store_true",
        help="Skip Alpaca client construction (offline test mode; bypasses reconciliation).",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Verbose logging")
    args = parser.parse_args()

    _configure_logging(args.verbose)

    config = LiveConfig.from_manifest(args.manifest)
    config.verify_against_manifest(args.manifest)
    logger.info("Config verified against %s", args.manifest)

    # Resolve API keys
    alpaca_key = resolve_api_key("ALPACA_API_KEY", "alpaca")
    alpaca_secret = resolve_api_key("ALPACA_SECRET_KEY", "alpaca")
    fmp_key = resolve_api_key("FMP_API_KEY", "fmp-server")

    # Create clients
    alpaca_client = None
    if args.no_alpaca:
        logger.info("Alpaca disabled via --no-alpaca")
    elif alpaca_key and alpaca_secret:
        alpaca_client = AlpacaClient(alpaca_key, alpaca_secret, config.alpaca_base_url)
    else:
        logger.warning("Alpaca keys not found; skipping reconciliation")

    from backtest.price_fetcher import PriceFetcher

    price_fetcher = PriceFetcher(api_key=fmp_key or "")

    state_db = StateDB(args.state_db)

    # Resolve trade date: CLI override > Alpaca clock > today
    if args.trade_date:
        trade_date = args.trade_date
        logger.info("Trade date overridden via --trade-date: %s", trade_date)
    elif alpaca_client:
        clock = alpaca_client.get_clock()
        # Alpaca clock timestamp is in ISO format
        trade_date = clock.get("timestamp", "")[:10]
        if not trade_date:
            trade_date = datetime.now(ET).strftime("%Y-%m-%d")
    else:
        trade_date = datetime.now(ET).strftime("%Y-%m-%d")

    run_id = f"sig_{trade_date.replace('-', '')}_{uuid.uuid4().hex[:6]}"

    try:
        generate_signals(
            config=config,
            state_db=state_db,
            alpaca_client=alpaca_client,
            price_fetcher=price_fetcher,
            report_file=args.report_file,
            output_dir=args.output_dir,
            trade_date=trade_date,
            run_id=run_id,
            force=args.force,
            dry_run=args.dry_run,
        )
    except KillSwitchError:
        sys.exit(3)
    except ReconciliationError:
        sys.exit(4)


if __name__ == "__main__":
    main()
