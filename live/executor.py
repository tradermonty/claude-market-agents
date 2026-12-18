#!/usr/bin/env python3
"""Order executor for live paper trading via Alpaca API.

Processes trade signals JSON (entries/exits) through a phased pipeline:
  A: Cancel stops + sell exits
  B: Poll sell orders until filled
  C: Recount positions
  D: Buy entries + place protective stops
  E: Poll buy orders until filled

Supports two execution modes:
  --phase all   : Run A-E in one process (default, day TIF only)
  --phase place : Run A-D, skip polling (for OPG pre-market orders)
  --phase poll  : Run poll phase only (DB-driven, no signals file needed)

Usage:
  python -m live.executor --signals-file signals.json [--phase place] [--dry-run] [-v]
  python -m live.executor --state-db live/state.db --phase poll [--dry-run] [-v]
"""

import argparse
import json
import logging
import math
import sys
import time
import uuid
from collections import Counter
from contextlib import suppress
from datetime import datetime
from decimal import Decimal
from typing import Any, Dict, List

import requests

from live.alpaca_client import AlpacaClient
from live.config import CANONICAL_MANIFEST_PATH, ET, LiveConfig, resolve_api_key
from live.state_db import TERMINAL_STATUSES, StateDB

logger = logging.getLogger(__name__)


class KillSwitchError(Exception):
    """Raised when the kill switch is engaged."""


class StrategyMismatchError(Exception):
    """Raised when signals contain a non-permitted strategy."""


def _send_kill_switch_alert(
    ticker: str,
    err: Exception,
    filled_qty: int,
    target_qty: int | None,
    fill_price: float,
) -> None:
    """Email an alert when the executor self-activates the kill switch.

    Best-effort: failures here are logged but do not propagate; the kill
    switch state in state_db is the authoritative protection. The 2026-03-17
    incident showed that without an alert the project went unmonitored for
    ~1.5 months, so this function exists primarily to surface that event
    promptly to a human operator.
    """
    import subprocess  # nosec B404 - used to invoke our own send_report.py
    from pathlib import Path

    # The remediation example below contains UPDATE/WHERE keywords for the
    # operator to copy/paste into sqlite3; it is not executed by this code.
    # The bandit B608 warning on this string concatenation is a false positive.
    sql_remediation_example = (  # nosec B608 - operator instruction, not executed
        '  sqlite3 live/state.db "UPDATE system_config '
        "SET value='false', updated_at=datetime('now') "
        "WHERE key='kill_switch';\""
    )
    alert_text = (
        f"KILL SWITCH activated automatically by executor.py at "
        f"{datetime.now().isoformat()}.\n\n"
        f"Reason: protection or exit requires review for ticker '{ticker}'.\n"
        f"Underlying error: {type(err).__name__}: {err}\n\n"
        f"Filled qty: {filled_qty} of {target_qty} @ {fill_price} "
        f"(check broker orders and exposure before acting).\n\n"
        f"Until kill_switch is set back to false in live/state.db, all "
        f"daily entry generation will halt. Re-enable with:\n"
        f"{sql_remediation_example}"
    )
    send_script = Path(__file__).resolve().parent.parent / "scripts" / "send_report.py"
    if not send_script.exists():
        logger.error("Kill-switch alert email skipped: %s missing", send_script)
        return
    try:
        # All argv elements are constants or sourced from this module's own
        # state, never untrusted user input.
        subprocess.run(  # nosec B603 - hardcoded argv, no shell, trusted inputs
            [
                "/opt/homebrew/bin/python3.11",
                str(send_script),
                "--alert-text",
                alert_text,
                "--subject",
                f"Market Agents - KILL SWITCH ACTIVATED ({ticker})",
            ],
            timeout=30,
            check=True,
        )
    except Exception as notify_err:
        logger.error("Failed to send kill-switch alert email: %s", notify_err)


def _is_duplicate_order_error(e: Exception) -> bool:
    """Check if error is a duplicate client_order_id rejection.

    Uses Alpaca error code as primary discriminant, message as fallback.
    """
    if not isinstance(e, requests.HTTPError) or e.response is None:
        return False
    if e.response.status_code not in (409, 422):
        return False
    try:
        body = e.response.json()
        # Alpaca error codes: 40910000 = "order already exists"
        code = body.get("code")
        if code is not None:
            return bool(code == 40910000)
        # code absent -> fall back to message
        msg = body.get("message", "").lower()
        return "already exists" in msg or "duplicate" in msg
    except (ValueError, AttributeError):
        return False  # Unknown -> not duplicate


def _parse_fill_price(order: dict, context: str) -> float | None:
    """Extract fill price from order dict. Returns None if unavailable."""
    raw = order.get("filled_avg_price")
    if raw is None:
        logger.warning("filled_avg_price is None for %s, deferring", context)
        return None
    try:
        price = float(raw)
        return price if math.isfinite(price) and price > 0 else None
    except (TypeError, ValueError):
        logger.warning("filled_avg_price invalid '%s' for %s", raw, context)
        return None


def _parse_fill_qty(order: dict, fallback_qty: int = 0) -> int:
    """Extract fill qty from order dict with fallback."""
    raw = order.get("filled_qty")
    if raw is None:
        return fallback_qty
    try:
        return int(raw)
    except (TypeError, ValueError):
        return fallback_qty


POLL_INTERVAL = 5  # seconds between order status polls
POLL_TIMEOUT = 60  # max seconds to wait for order fill (phase B/E)
POLL_TIMEOUT_OPG = 300  # max seconds for poll phase (OPG fill waiting)


def _generate_run_id(trade_date: str) -> str:
    """Generate a unique run ID for this execution."""
    short_uuid = uuid.uuid4().hex[:8]
    return f"exec-{trade_date}-{short_uuid}"


def halt_and_alert(
    db: StateDB, ticker: str, error: Exception, shares: int, price: float, target: int | None = None
) -> None:
    logger.critical("Protection requires review for %s: %s", ticker, error)
    db.set_kill_switch(True)
    _send_kill_switch_alert(ticker, error, shares, target, price)


def _entry_safe(client: AlpacaClient, config: LiveConfig, entry: dict, qty: int) -> bool:
    """Fail closed at submission. Market fills can still slip after this check."""
    try:
        ask = client.latest_ask(entry["ticker"])
        price = float(entry["report_price"])
        stop = float(entry["stop_price"])
        return (
            type(qty) is int
            and qty > 0
            and math.isfinite(ask)
            and math.isfinite(price)
            and 0 < stop < ask
            and price > 0
            and abs(price - ask) <= 0.10 * ask
            and qty * ask <= config.position_size * 1.10
            and stop == round(price * (1 - config.stop_loss_pct / 100), 2)
        )
    except Exception as exc:
        logger.warning("Entry quote unavailable for %s (%s)", entry["ticker"], type(exc).__name__)
        return False


def _verified_buy(order: dict | None, client_id: str, ticker: str, qty: int) -> dict:
    """Only adopt a matching standalone buy, never another order or an attached leg."""
    if (
        not order
        or not isinstance(order.get("id"), str)
        or not order["id"].strip()
        or order.get("client_order_id") != client_id
        or order.get("symbol") != ticker
        or order.get("side") != "buy"
        or type(qty) is not int
        or qty <= 0
        or str(order.get("qty")) != str(qty)
        or order.get("type", "market") != "market"
        or order.get("order_class") not in (None, "", "simple")
        or order.get("legs")
    ):
        raise ValueError(f"Unable to verify buy {client_id}. Check broker before resuming")
    if "filled_qty" in order or order.get("status") in TERMINAL_STATUSES:
        shares = _parse_fill_qty(order, -1)
        if (
            not 0 <= shares <= qty
            or str(order.get("filled_qty")) != str(shares)
            or (order.get("status") == "filled" and shares != qty)
            or (shares and _parse_fill_price(order, ticker) is None)
        ):
            raise ValueError(f"Invalid fill for {client_id}")
    return order


def _resolve_pending_buy(client: AlpacaClient, db: StateDB, row: dict) -> dict:
    """An unacknowledged intent may already be filled. Never resubmit it."""
    client_id = row["client_order_id"]
    order = _verified_buy(
        client.get_order_by_client_id(client_id), client_id, row["ticker"], row["qty"]
    )
    db.bind_entry_order(row["order_id"], order["id"])
    return order


def _prior_buy(
    client: AlpacaClient,
    db: StateDB,
    config: LiveConfig,
    client_id: str,
    entry: dict,
    trade_date: str,
    run_id: str,
) -> tuple[dict | None, dict | None]:
    """Return the persisted plan and, when recovered, the broker's first observation."""
    row = db.get_order_by_client_id(client_id)
    if row is not None:
        if row["status"] in TERMINAL_STATUSES or row["alpaca_order_id"]:
            # Already tracked. Leave pending IDs to the idempotent scheduled poll,
            # including legacy entries with broker-managed stops.
            return row, None
        return row, _resolve_pending_buy(client, db, row)

    # Earlier versions could submit without persisting the intent.
    broker = client.get_order_by_client_id(client_id)
    ticker = entry["ticker"]
    if broker is None:
        # A new date produces a new client ID. An interrupted earlier buy
        # can still be working even if the position snapshot is empty.
        if db.get_pending_entry_by_ticker(ticker) is not None:
            raise ValueError("Reconcile the outstanding buy before placing another")
        return None, None
    qty = entry.get("qty", entry.get("shares", 0))
    order = _verified_buy(broker, client_id, ticker, qty)
    stop = float(entry["stop_price"])
    expected = round(float(entry["report_price"]) * (1 - config.stop_loss_pct / 100), 2)
    if not math.isfinite(stop) or stop <= 0 or stop != expected:
        raise ValueError(f"Invalid recovery plan for {client_id}")
    db.add_order(
        client_order_id=client_id,
        ticker=ticker,
        side="buy",
        intent="entry",
        trade_date=trade_date,
        qty=qty,
        run_id=run_id,
        alpaca_order_id=order["id"],
        planned_stop_price=stop,
    )
    return db.get_order_by_client_id(client_id), order


def _verify_recovered_holding(client: AlpacaClient, ticker: str, shares: int) -> None:
    """A previously filled order may no longer represent the current holding."""
    holdings = [p for p in client.get_positions() if p["symbol"] == ticker]
    if (
        len(holdings) != 1
        or holdings[0].get("side") != "long"
        or Decimal(str(holdings[0].get("qty"))) != shares
    ):
        raise ValueError("Prior buy no longer matches broker holdings")


def _confirmed_stop(
    order: dict | None, client_id: str, ticker: str, qty: int, stop: float | None
) -> bool:
    """A local stop row or a duplicate-ID response alone cannot confirm protection."""
    if not order:
        return False
    try:
        price = float(order["stop_price"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return False
    return bool(
        isinstance(order.get("id"), str)
        and order["id"].strip()
        and order.get("client_order_id") == client_id
        and order.get("symbol") == ticker
        and order.get("side") == "sell"
        and order.get("type") == "stop"
        and order.get("time_in_force", "gtc") == "gtc"
        and order.get("status") in ("new", "accepted", "pending_new")
        and str(order.get("qty")) == str(qty)
        and str(order.get("filled_qty")) == "0"
        and stop is not None
        and math.isfinite(stop)
        and stop > 0
        and price == stop
    )


def _check_buy_progress(item: dict, order: dict) -> None:
    """Reject contradictory observations before overwriting a known partial fill."""
    previous = item.get("observed_qty") or 0
    status = order.get("status")
    if (
        order.get("id", item["alpaca_order_id"]) != item["alpaca_order_id"]
        or order.get("symbol", item["ticker"]) != item["ticker"]
        or order.get("side", "buy") != "buy"
    ):
        raise ValueError("Buy order identity mismatch")
    if "filled_qty" not in order and not previous and status not in ("filled", "partially_filled"):
        return
    shares = _parse_fill_qty(order, -1)
    if (
        not previous <= shares <= item["qty"]
        or str(shares) != str(order.get("filled_qty"))
        or (status == "filled" and shares != item["qty"])
        or (status == "partially_filled" and not shares)
    ):
        raise ValueError("Inconsistent buy fill quantity")
    item["observed_qty"] = shares


def _poll_orders(
    alpaca_client: AlpacaClient | None,
    state_db: StateDB,
    order_ids: List[Dict[str, Any]],
    dry_run: bool = False,
    poll_timeout: int = POLL_TIMEOUT,
) -> Dict[str, Dict[str, Any]]:
    """Poll a list of orders until all are filled or timeout.

    Args:
        order_ids: list of dicts with keys: alpaca_order_id, db_order_id, ticker
        poll_timeout: max seconds to wait for fills
    Returns:
        dict mapping alpaca_order_id to final order status dict
    """
    if dry_run or not order_ids:
        return {}
    assert alpaca_client is not None

    results = {}
    partials: dict[str, dict] = {}
    pending = list(order_ids)
    elapsed = 0

    while pending and elapsed < poll_timeout:
        time.sleep(POLL_INTERVAL)
        elapsed += POLL_INTERVAL
        still_pending = []

        for item in pending:
            alpaca_id = item["alpaca_order_id"]
            db_id = item["db_order_id"]
            ticker = item["ticker"]

            try:
                # A recovered terminal fill is already confirmed. Do not lose it
                # if the order-by-ID endpoint is also unavailable.
                if item.get("recovered_buy"):
                    item["was_recovered"] = True
                order = item.pop("recovered_buy", None) or alpaca_client.get_order(alpaca_id)
                if not isinstance(order, dict):
                    raise ValueError("Invalid broker response")
            except Exception as e:
                logger.error("Failed to poll order %s (%s): %s", alpaca_id, ticker, e)
                still_pending.append(item)
                continue

            status = order.get("status", "unknown")
            if "position_id" in item and status in TERMINAL_STATUSES:
                # The exit and its position must settle together after validation.
                results[alpaca_id] = order
                continue
            if "entry" in item or "planned_stop_price" in item:
                try:
                    _check_buy_progress(item, order)
                except ValueError as error:
                    halt_and_alert(
                        state_db, ticker, error, item.get("observed_qty") or 0, 0, item["qty"]
                    )
                    # The DB row stays pending. Do not cancel or submit another
                    # order against an inconsistent broker snapshot.
                    continue
            if status == "filled":
                fill_price = _parse_fill_price(order, f"{ticker}/{alpaca_id}")
                if fill_price is None:
                    still_pending.append(item)
                    continue
                filled_qty = _parse_fill_qty(order)
                state_db.update_order_status(
                    db_id,
                    # A crash between fill and stop must leave a pollable entry.
                    status="protection_pending"
                    if "entry" in item or "planned_stop_price" in item
                    else "filled",
                    fill_price=fill_price,
                    filled_qty=filled_qty,
                    remaining_qty=0,
                )
                results[alpaca_id] = order
                logger.info(
                    "Order filled: %s %s @ %.2f (qty=%d)",
                    ticker,
                    alpaca_id,
                    fill_price,
                    filled_qty,
                )
            elif status == "partially_filled":
                partials[alpaca_id] = order
                filled_qty = _parse_fill_qty(order)
                try:
                    total_qty = int(order.get("qty", 0) or 0)
                except (TypeError, ValueError):
                    total_qty = 0
                remaining = total_qty - filled_qty
                state_db.update_order_status(
                    db_id,
                    status="partially_filled",
                    filled_qty=filled_qty,
                    remaining_qty=remaining,
                )
                logger.warning(
                    "Partial fill: %s filled=%d remaining=%d",
                    ticker,
                    filled_qty,
                    remaining,
                )
                still_pending.append(item)
            elif status in (
                "canceled",
                "expired",
                "rejected",
                "done_for_day",
                "suspended",
            ):
                # A canceled buy can still have executed shares.
                if ("entry" in item or "planned_stop_price" in item) and _parse_fill_qty(order) > 0:
                    if _parse_fill_price(order, ticker) is None:
                        halt_and_alert(
                            state_db,
                            ticker,
                            ValueError("Missing partial fill price"),
                            _parse_fill_qty(order),
                            0,
                        )
                        still_pending.append(item)
                        continue
                    state_db.update_order_status(
                        db_id,
                        status="protection_pending",
                        filled_qty=_parse_fill_qty(order),
                        fill_price=float(order["filled_avg_price"]),
                        remaining_qty=0,
                    )
                    results[alpaca_id] = order
                    continue
                reason = order.get("reject_reason") or status
                state_db.update_order_status(
                    db_id,
                    status=status,
                    reject_reason=reason,
                )
                results[alpaca_id] = order
                logger.warning("Order %s: %s (%s)", status, ticker, alpaca_id)
            else:
                still_pending.append(item)

        pending = still_pending

    if pending:
        for item in pending:
            aid = item["alpaca_order_id"]
            if aid in partials and "position_id" in item:
                results[aid] = partials[aid]
                continue
            if aid in partials and ("entry" in item or "planned_stop_price" in item):
                # Freeze the size before submitting one protective order. A fill
                # may race the cancellation, so use the final broker quantity.
                partial = partials[aid]
                try:
                    with suppress(requests.HTTPError):
                        alpaca_client.cancel_order(aid)
                    final = alpaca_client.get_order(aid)
                    _check_buy_progress(item, final)
                    shares = _parse_fill_qty(final)
                    price = _parse_fill_price(final, item["ticker"])
                    if (
                        final["status"] not in ("filled", "canceled", "expired")
                        or not 0 < _parse_fill_qty(partial) <= shares <= item["qty"]
                        or price is None
                    ):
                        raise ValueError("Partial entry not settled")
                    state_db.update_order_status(
                        item["db_order_id"],
                        status="protection_pending",
                        filled_qty=shares,
                        fill_price=price,
                        remaining_qty=0,
                    )
                    results[aid] = final
                except Exception as error:
                    halt_and_alert(
                        state_db,
                        item["ticker"],
                        error,
                        _parse_fill_qty(partial),
                        _parse_fill_price(partial, item["ticker"]) or 0,
                        item["qty"],
                    )
                continue
            logger.warning(
                "Order poll timeout: %s (%s)",
                item["ticker"],
                item["alpaca_order_id"],
            )

    return results


def _verify_sell(order: dict, ticker: str, order_id: str, qty: int) -> None:
    if (
        not isinstance(order_id, str)
        or not order_id.strip()
        or order.get("id", order_id) != order_id
        or order.get("symbol", ticker) != ticker
        or order.get("side", "sell") != "sell"
        or Decimal(str(order.get("qty", qty))) != qty
    ):
        raise ValueError("Sell order identity or quantity mismatch")


def _settle_exit(db: StateDB, item: dict, result: dict | None) -> bool:
    """Leave unresolved orders pollable and never release a slot for a partial exit."""
    ticker = item["ticker"]
    qty = item["qty"]
    try:
        if not result:
            raise RuntimeError("Exit not confirmed before timeout")
        _verify_sell(result, ticker, item["alpaca_order_id"], qty)
        status = result["status"]
        if status != "filled":
            if status in TERMINAL_STATUSES:
                db.update_order_status(
                    item["db_order_id"],
                    status,
                    filled_qty=_parse_fill_qty(result),
                    reject_reason=result.get("reject_reason") or status,
                )
            raise RuntimeError(f"Exit not fully filled ({status})")
        price = _parse_fill_price(result, ticker)
        if price is None or Decimal(str(result["filled_qty"])) != qty:
            raise ValueError("Unverified exit price or quantity")
        db.record_exit_fill(item["db_order_id"], price, qty, item["exit_reason"])
        return True
    except Exception as exc:
        observed = _parse_fill_qty(result) if isinstance(result, dict) else 0
        halt_and_alert(db, ticker, exc, observed, item["entry_price"], qty)
        return False


def _check_exit(client: AlpacaClient, db: StateDB, row: dict) -> bool:
    """Check once per scheduled poll, without delaying protection of incoming fills."""
    result: dict | None
    try:
        if row["alpaca_order_id"]:
            result = client.get_order(row["alpaca_order_id"])
        else:
            result = client.get_order_by_client_id(row["client_order_id"])
            if not result or result.get("client_order_id") != row["client_order_id"]:
                raise ValueError("Exit acknowledgement unresolved")
            if (
                result.get("symbol") != row["ticker"]
                or result.get("side") != "sell"
                or result.get("qty") is None
            ):
                raise ValueError("Recovered exit identity mismatch")
            _verify_sell(result, row["ticker"], result["id"], row["qty"])
            db.bind_broker_order(row["order_id"], result["id"])
            row = {**row, "alpaca_order_id": result["id"]}
    except Exception as exc:
        halt_and_alert(db, row["ticker"], exc, row["filled_qty"] or 0, 0, row["qty"])
        return False
    return _settle_exit(
        db,
        {
            **row,
            "db_order_id": row["order_id"],
            "entry_price": 0,
            "exit_reason": "signal_exit_recovered",
        },
        result,
    )


def _is_market_hours_et(alpaca_client: AlpacaClient | None) -> bool:
    """Check if current time is within market hours (9:28-19:00 ET).

    Uses Alpaca clock timestamp for accuracy, falls back to local time.
    Returns True if within market hours (OPG should be blocked).
    """
    try:
        if alpaca_client:
            clock = alpaca_client.get_clock()
            ts = clock.get("timestamp", "")
            if ts:
                # Alpaca returns ISO format timestamp
                clock_dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                et_now = clock_dt.astimezone(ET)
            else:
                et_now = datetime.now(ET)
        else:
            et_now = datetime.now(ET)
    except Exception:
        et_now = datetime.now(ET)

    hour, minute = et_now.hour, et_now.minute
    # Block OPG between 9:28 ET and 19:00 ET
    after_928 = (hour > 9) or (hour == 9 and minute >= 28)
    before_1900 = hour < 19
    return after_928 and before_1900


def execute_signals(
    config: LiveConfig,
    state_db: StateDB,
    alpaca_client: AlpacaClient | None,
    signals: Dict[str, Any],
    trade_date: str,
    run_id: str,
    dry_run: bool = False,
    skip_time_check: bool = False,
    skip_poll: bool = False,
) -> Dict[str, int]:
    """Execute trade signals through the phased pipeline.

    Returns dict with counts: exits_executed, entries_executed, skipped.
    Calls sys.exit(3) if kill switch is on.
    """
    # Kill switch check
    if state_db.is_kill_switch_on():
        logger.critical("KILL SWITCH is ON. Aborting execution.")
        raise KillSwitchError("Kill switch is ON")

    # Strategy guard: only execute the manifest-aligned primary signal file.
    strategy = signals.get("strategy", "")
    signal_role = signals.get("signal_role", "")
    expected_strategy = config.primary_strategy_id
    if strategy != expected_strategy or signal_role != "execution":
        logger.error(
            "Refusing to execute non-primary signals "
            "(strategy=%s, role=%s, expected_strategy=%s, expected_role=execution).",
            strategy,
            signal_role,
            expected_strategy,
        )
        raise StrategyMismatchError(
            f"Expected strategy={expected_strategy}/role=execution; "
            f"got strategy={strategy}/role={signal_role}"
        )

    if not dry_run:
        assert alpaca_client is not None
    # Local binding for mypy narrowing (used only in non-dry-run paths)
    client: AlpacaClient = alpaca_client  # type: ignore[assignment]

    is_opg = config.entry_tif == "opg"

    state_db.add_run_log(
        run_id=run_id,
        run_date=trade_date,
        phase="place" if skip_poll else "execute",
        signals_file=str(signals.get("_source_file", "")),
    )

    exits = signals.get("exits", [])
    entries = signals.get("entries", [])
    counts = {"exits_executed": 0, "entries_executed": 0, "skipped": 0, "stop_filled_unresolved": 0}

    # A prior timeout or crash must not free a slot or trigger a new sell.
    if not dry_run:
        for row in state_db.get_pending_orders(
            trade_date, "exit", "sell", include_prior_exits=True
        ):
            if not _check_exit(client, state_db, row):
                state_db.complete_run_log(
                    run_id, "completed_with_errors", error_message="Exit unresolved"
                )
                counts["skipped"] += len(entries) + len(exits)
                return counts

    # ── Phase A: Stop Cancel + Sell ─────────────────────────────────────
    sell_orders_to_poll: List[Dict[str, Any]] = []

    for ex in exits:
        ticker = ex["ticker"]
        position_id = ex.get("position_id")
        qty = ex.get("qty", ex.get("current_shares", ex.get("shares", 0)))
        stop_order_id = ex.get("stop_order_id")

        logger.info("Phase A: processing exit for %s (position_id=%s)", ticker, position_id)

        # The generator puts the rotation candidate first. Do not liquidate
        # the existing holding for an already ineligible replacement.
        if (
            not dry_run
            and ex.get("reason") == "rotated_out"
            and (
                not entries
                or state_db.get_pending_entry_by_ticker(entries[0]["ticker"]) is not None
                or not _entry_safe(client, config, entries[0], entries[0].get("qty", 0))
            )
        ):
            counts["skipped"] += 1
            continue

        # Resolve retries before removing protection.
        client_order_id = f"{trade_date}_{ticker}_exit_sell"

        if state_db.get_order_by_client_id(client_order_id):
            logger.info("Sell order already recorded for %s", ticker)
            continue

        if dry_run:
            logger.info("[DRY RUN] Would sell %d shares of %s", qty, ticker)
            counts["exits_executed"] += 1
            continue

        # The signal may predate reconciliation of yesterday's exit. Never
        # cancel a replacement position's protection or sell stale quantities.
        position = next(
            (p for p in state_db.get_open_positions() if p["position_id"] == position_id), None
        )
        if (
            not position
            or position["ticker"] != ticker
            or type(qty) is not int
            or qty <= 0
            or position["actual_shares"] != qty
            or position["stop_order_id"] != stop_order_id
        ):
            halt_and_alert(state_db, ticker, ValueError("Stale exit signal"), 0, 0, qty)
            counts["skipped"] += 1
            continue
        try:
            existing_sell = client.get_order_by_client_id(client_order_id)
            if existing_sell:
                # Older versions could submit before inserting the local row.
                _verify_sell(existing_sell, ticker, existing_sell["id"], qty)
                if (
                    existing_sell.get("client_order_id") != client_order_id
                    or existing_sell.get("side") != "sell"
                    or existing_sell.get("symbol") != ticker
                    or existing_sell.get("qty") is None
                ):
                    raise ValueError("Exit client ID mismatch")
                oid = state_db.add_order(
                    client_order_id,
                    ticker,
                    "sell",
                    "exit",
                    trade_date,
                    qty,
                    run_id,
                    existing_sell["id"],
                    exit_position_id=position_id,
                )
                recovered = {
                    "ticker": ticker,
                    "qty": qty,
                    "alpaca_order_id": existing_sell["id"],
                    "db_order_id": oid,
                    "entry_price": position["entry_price"],
                    "exit_reason": "signal_exit_recovered",
                }
                if _settle_exit(state_db, recovered, existing_sell):
                    counts["exits_executed"] += 1
                else:
                    counts["stop_filled_unresolved"] += 1
                continue
        except Exception as exc:
            halt_and_alert(state_db, ticker, exc, 0, position["entry_price"], qty)
            counts["skipped"] += 1
            continue

        # A-1/A-2: Cancel existing stop order
        if stop_order_id:
            try:
                client.cancel_order(stop_order_id)
                logger.info("Requested stop cancellation %s for %s", stop_order_id, ticker)
            except requests.HTTPError as e:
                logger.warning(
                    "Stop cancellation for %s: HTTP %s",
                    ticker,
                    e.response.status_code if e.response is not None else "?",
                )
                if e.response is None or e.response.status_code != 422:
                    halt_and_alert(state_db, ticker, e, qty, ex.get("entry_price", 0))
                    counts["skipped"] += 1
                    continue
            except Exception as err:
                halt_and_alert(state_db, ticker, err, qty, ex.get("entry_price", 0))
                counts["skipped"] += 1
                continue
            try:
                # A successful DELETE acknowledges the request, not a zero fill.
                prior = client.get_order(stop_order_id)
                _verify_sell(prior, ticker, stop_order_id, qty)
                status = prior["status"]
                shares = Decimal(str(prior["filled_qty"]))
                if status == "filled" and position_id and shares == qty:
                    exit_price = _parse_fill_price(prior, ticker)
                    if exit_price is None:
                        raise ValueError("Unverified stop fill price")
                    entry_price = position["entry_price"]
                    state_db.close_position(
                        position_id=position_id,
                        exit_date=trade_date,
                        exit_price=exit_price,
                        exit_reason="stop_filled",
                        pnl=(exit_price - entry_price) * qty,
                        return_pct=(exit_price / entry_price - 1) * 100 if entry_price else 0,
                    )
                    counts["exits_executed"] += 1
                    continue
                if status not in ("canceled", "expired") or shares != 0:
                    raise ValueError("Stop cancellation or remaining quantity uncertain")
            except Exception as err:
                halt_and_alert(state_db, ticker, err, qty, ex.get("entry_price", 0))
                counts["stop_filled_unresolved"] += 1
                continue
            state_db.update_stop_order_id(position_id, None)

        try:
            positions = [p for p in client.get_positions() if p["symbol"] == ticker]
            if (
                len(positions) != 1
                or positions[0].get("side", "long") != "long"
                or Decimal(str(positions[0]["qty"])) != qty
            ):
                raise ValueError("Broker shares do not match planned exit")
            # Persist before POST. A timeout must leave an ID to reconcile, not
            # permission to submit another sell.
            db_order_id = state_db.add_order(
                client_order_id,
                ticker,
                "sell",
                "exit",
                trade_date,
                qty,
                run_id,
                exit_position_id=position_id,
            )
            order = client.place_order(
                symbol=ticker,
                qty=qty,
                side="sell",
                type="market",
                time_in_force="day",
                client_order_id=client_order_id,
            )
            alpaca_order_id = order["id"]
            _verify_sell(order, ticker, alpaca_order_id, qty)
            state_db.bind_broker_order(db_order_id, alpaca_order_id)
            if order.get("status") in TERMINAL_STATUSES and order["status"] != "filled":
                state_db.update_order_status(
                    db_order_id, order["status"], filled_qty=_parse_fill_qty(order)
                )
                raise ValueError("Exit order not accepted")
            sell_orders_to_poll.append(
                {
                    "alpaca_order_id": alpaca_order_id,
                    "db_order_id": db_order_id,
                    "ticker": ticker,
                    "position_id": position_id,
                    "entry_price": ex.get("entry_price", 0),
                    "exit_reason": ex.get("reason", "signal_exit"),
                    "qty": qty,
                }
            )
            counts["exits_executed"] += 1
            logger.info("Placed sell order for %s: %s", ticker, alpaca_order_id)
        except Exception as e:
            halt_and_alert(state_db, ticker, e, qty, ex.get("entry_price", 0))
            counts["skipped"] += 1

    # ── Phase B: Sell Polling ───────────────────────────────────────────
    sell_results = _poll_orders(client, state_db, sell_orders_to_poll, dry_run)

    for item in sell_orders_to_poll:
        if not _settle_exit(state_db, item, sell_results.get(item["alpaca_order_id"])):
            counts["exits_executed"] -= 1
            counts["stop_filled_unresolved"] += 1

    # ── Phase C: Position Recount ───────────────────────────────────────
    if is_opg and skip_poll:
        # Confirmed exits have already been removed from the open positions.
        real_open_count = len(state_db.get_open_positions())
    elif not dry_run:
        real_positions = client.get_positions()
        real_open_count = len(real_positions)
    else:
        open_db_positions = state_db.get_open_positions()
        real_open_count = len(open_db_positions)

    real_available = config.max_positions - real_open_count
    logger.info(
        "Phase C: %d open positions, %d slots available",
        real_open_count,
        real_available,
    )

    # ── Phase D: Buy + Stop (with time guard) ───────────────────────────
    buy_orders_to_poll: List[Dict[str, Any]] = []

    for entry in entries:
        ticker = entry["ticker"]
        qty = entry.get("qty", entry.get("shares", 0))
        stop_price = entry.get("stop_price", 0)

        client_order_id = f"{trade_date}_{ticker}_entry_buy"
        if not dry_run:
            if state_db.is_kill_switch_on():
                counts["skipped"] += 1
                continue
            # Reconcile before the guards that apply only to new exposure.
            try:
                existing, recovered_buy = _prior_buy(
                    client, state_db, config, client_order_id, entry, trade_date, run_id
                )
            except Exception as exc:
                halt_and_alert(state_db, ticker, exc, 0, 0, qty)
                counts["skipped"] += 1
                continue
            if existing:
                if recovered_buy:
                    buy_orders_to_poll.append(
                        {
                            "alpaca_order_id": recovered_buy["id"],
                            "db_order_id": existing["order_id"],
                            "ticker": ticker,
                            "qty": existing["qty"],
                            "observed_qty": existing["filled_qty"],
                            "stop_price": existing["planned_stop_price"],
                            "entry": entry,
                            "recovered_buy": recovered_buy,
                        }
                    )
                    real_available -= 1
                counts["entries_executed"] += 1
                continue

        # Time guard
        if not skip_time_check and not dry_run:
            if is_opg:
                # OPG mode: block if market is open (9:28-19:00 ET)
                if _is_market_hours_et(client):
                    logger.warning(
                        "OPG entry blocked for %s: market hours (9:28-19:00 ET)",
                        ticker,
                    )
                    counts["skipped"] += 1
                    continue
            else:
                try:
                    clock = client.get_clock()
                    if clock.get("is_open"):
                        now_et = datetime.now(ET)
                        market_open_et = now_et.replace(
                            hour=9,
                            minute=30,
                            second=0,
                            microsecond=0,
                        )
                        minutes_since_open = (now_et - market_open_et).total_seconds() / 60
                        if minutes_since_open > config.entry_cutoff_minutes:
                            logger.warning(
                                "Entry blocked for %s: %d min after open (cutoff=%d)",
                                ticker,
                                int(minutes_since_open),
                                config.entry_cutoff_minutes,
                            )
                            counts["skipped"] += 1
                            continue
                except Exception as e:
                    logger.warning("Time guard check failed: %s (proceeding)", e)

        # Slot check
        if real_available <= 0:
            logger.warning("No slots available, skipping entry for %s", ticker)
            counts["skipped"] += 1
            continue

        if not dry_run and (
            state_db.is_kill_switch_on() or not _entry_safe(client, config, entry, qty)
        ):
            logger.warning("Entry blocked by protection or quote guard for %s", ticker)
            counts["skipped"] += 1
            continue

        # Buying power check
        if not dry_run:
            try:
                account = client.get_account()
                buying_power = float(account.get("buying_power", 0))
                if buying_power < config.min_buying_power:
                    logger.warning(
                        "Insufficient buying power ($%.2f < $%.2f), skipping %s",
                        buying_power,
                        config.min_buying_power,
                        ticker,
                    )
                    counts["skipped"] += 1
                    continue
            except Exception as e:
                logger.error("Failed to check buying power: %s", e)
                counts["skipped"] += 1
                continue

        # Daily order limit check
        trade_order_count = state_db.get_daily_order_count(
            trade_date, intent="entry"
        ) + state_db.get_daily_order_count(trade_date, intent="exit")
        stop_order_count = state_db.get_daily_order_count(trade_date, intent="stop")

        if trade_order_count >= config.max_daily_trade_orders:
            logger.warning(
                "Daily trade order limit reached (%d/%d), skipping %s",
                trade_order_count,
                config.max_daily_trade_orders,
                ticker,
            )
            counts["skipped"] += 1
            continue

        if stop_order_count >= config.max_daily_stop_orders:
            logger.warning(
                "Daily stop order limit reached (%d/%d), skipping %s",
                stop_order_count,
                config.max_daily_stop_orders,
                ticker,
            )
            counts["skipped"] += 1
            continue

        if dry_run:
            logger.info(
                "[DRY RUN] Would buy %d shares of %s (stop=%.2f, tif=%s)",
                qty,
                ticker,
                stop_price,
                config.entry_tif,
            )
            counts["entries_executed"] += 1
            real_available -= 1
            continue

        # Persist the original stop plan before submission. A timeout or a
        # process restart must leave enough information for a DB-only poll.
        db_order_id = state_db.add_order(
            client_order_id=client_order_id,
            ticker=ticker,
            side="buy",
            intent="entry",
            trade_date=trade_date,
            qty=qty,
            run_id=run_id,
            planned_stop_price=stop_price,
        )
        recovered_buy = None
        try:
            try:
                order = client.place_order(
                    symbol=ticker,
                    qty=qty,
                    side="buy",
                    type="market",
                    time_in_force="opg" if is_opg else "day",
                    client_order_id=client_order_id,
                )
                alpaca_order_id = order["id"]
                if not isinstance(alpaca_order_id, str) or not alpaca_order_id.strip():
                    raise ValueError("Missing buy acknowledgement")
            except Exception as exc:
                logger.warning(
                    "Checking unacknowledged buy %s (%s)", client_order_id, type(exc).__name__
                )
                recovered_buy = _verified_buy(
                    client.get_order_by_client_id(client_order_id), client_order_id, ticker, qty
                )
                alpaca_order_id = recovered_buy["id"]
            state_db.bind_entry_order(db_order_id, alpaca_order_id)
        except Exception as exc:
            halt_and_alert(state_db, ticker, exc, 0, 0, qty)
            counts["skipped"] += 1
            continue

        buy_orders_to_poll.append(
            {
                "alpaca_order_id": alpaca_order_id,
                "db_order_id": db_order_id,
                "ticker": ticker,
                "qty": qty,
                "stop_price": stop_price,
                "entry": entry,
                "recovered_buy": recovered_buy,
            }
        )

        real_available -= 1
        counts["entries_executed"] += 1

    # ── Phase E: Buy Polling ────────────────────────────────────────────
    if skip_poll:
        # Do not wait for OPG fills, but protect any already confirmed during recovery.
        buy_orders_to_poll = [
            item
            for item in buy_orders_to_poll
            if (item.get("recovered_buy") or {}).get("status") in TERMINAL_STATUSES
        ]
    if buy_orders_to_poll:
        buy_results = _poll_orders(
            client,
            state_db,
            buy_orders_to_poll,
            dry_run,
        )

        for item in buy_orders_to_poll:
            alpaca_id = item["alpaca_order_id"]
            ticker = item["ticker"]
            entry = item["entry"]

            if alpaca_id in buy_results:
                result = buy_results[alpaca_id]
                if result.get("status") == "filled" or _parse_fill_qty(result) > 0:
                    fill_price = _parse_fill_price(result, f"buy/{ticker}")
                    if fill_price is None:
                        continue  # Defer — will be picked up next poll
                    filled_qty = _parse_fill_qty(result)
                    stop_client_id = f"{trade_date}_{ticker}_stop_sell"
                    if item.get("was_recovered"):
                        try:
                            _verify_recovered_holding(client, ticker, filled_qty)
                            if any(p["ticker"] == ticker for p in state_db.get_open_positions()):
                                raise ValueError("Already tracking this ticker")
                            if (
                                sum(
                                    r["ticker"] == ticker
                                    for r in state_db.get_pending_orders(
                                        trade_date, "entry", "buy", include_prior_entries=True
                                    )
                                )
                                != 1
                            ):
                                raise ValueError("Overlapping entry orders")
                        except Exception as exc:
                            halt_and_alert(
                                state_db, ticker, exc, filled_qty, fill_price, item["qty"]
                            )
                            continue
                    try:
                        stop_order = client.place_order(
                            symbol=ticker,
                            qty=filled_qty,
                            side="sell",
                            type="stop",
                            time_in_force="gtc",
                            stop_price=item["stop_price"],
                            client_order_id=stop_client_id,
                        )
                        if stop_order.get("status") in TERMINAL_STATUSES:
                            raise ValueError("Protective order not active")
                        actual_stop_order_id = stop_order["id"]
                        state_db.add_order(
                            client_order_id=stop_client_id,
                            ticker=ticker,
                            side="sell",
                            intent="stop",
                            trade_date=trade_date,
                            qty=filled_qty,
                            run_id=run_id,
                            alpaca_order_id=actual_stop_order_id,
                        )
                        logger.info(
                            "Placed GTC stop for %s: %s @ %.2f",
                            ticker,
                            actual_stop_order_id,
                            item["stop_price"],
                        )
                    except Exception as e:
                        logger.critical(
                            "FAILED to place stop for %s: %s — ACTIVATING KILL SWITCH",
                            ticker,
                            e,
                        )
                        actual_stop_order_id = None
                        halt_and_alert(state_db, ticker, e, filled_qty, fill_price, item.get("qty"))

                    # Record position
                    position_id = state_db.add_position(
                        ticker=ticker,
                        entry_date=trade_date,
                        entry_price=fill_price,
                        target_shares=item["qty"],
                        actual_shares=filled_qty,
                        invested=fill_price * filled_qty,
                        stop_price=item["stop_price"],
                        stop_order_id=actual_stop_order_id,
                        score=entry.get("score"),
                        grade=entry.get("grade"),
                        grade_source=entry.get("grade_source"),
                        report_date=entry.get("report_date"),
                        company_name=entry.get("company_name"),
                        gap_size=entry.get("gap_size"),
                    )
                    state_db.update_order_status(item["db_order_id"], result["status"])
                    logger.info(
                        "Recorded position %d: %s %d shares @ %.2f",
                        position_id,
                        ticker,
                        filled_qty,
                        fill_price,
                    )

    # Complete run log
    run_status = "completed"
    error_msg = None
    if counts["stop_filled_unresolved"] > 0:
        run_status = "completed_with_errors"
        error_msg = f"{counts['stop_filled_unresolved']} stop-filled positions unresolved"

    state_db.complete_run_log(
        run_id=run_id,
        status=run_status,
        exits_count=counts["exits_executed"],
        entries_count=counts["entries_executed"],
        skipped_count=counts["skipped"],
        error_message=error_msg,
    )

    logger.info(
        "Execution complete: exits=%d entries=%d skipped=%d stop_filled_unresolved=%d",
        counts["exits_executed"],
        counts["entries_executed"],
        counts["skipped"],
        counts["stop_filled_unresolved"],
    )
    return counts


def execute_poll_phase(
    config: LiveConfig,
    state_db: StateDB,
    alpaca_client: AlpacaClient | None,
    trade_date: str,
    run_id: str,
    dry_run: bool = False,
    poll_timeout: int = POLL_TIMEOUT_OPG,
) -> Dict[str, int]:
    """Reconcile outstanding market exits and protect filled entries.

    DB-driven — no signals file needed. Idempotent: safe to run multiple times.
    Returns dict with counts: filled, stops_placed, unprotected, still_pending.
    """
    pending = state_db.get_pending_orders(
        trade_date, include_prior_exits=True, include_prior_entries=True
    )
    pending_entries = [r for r in pending if r["intent"] == "entry" and r["side"] == "buy"]
    pending_exits = [r for r in pending if r["intent"] == "exit" and r["side"] == "sell"]

    if config.entry_tif != "opg":
        if not pending_entries and not pending_exits:
            logger.info("Poll phase skipped: no pending entries or exits")
            state_db.add_run_log(run_id=run_id, run_date=trade_date, phase="poll_skipped")
            state_db.complete_run_log(run_id=run_id, status="completed")
            return {
                "filled": 0,
                "stops_placed": 0,
                "unprotected": 0,
                "still_pending": 0,
            }
        logger.info(
            "Poll phase: entry_tif=%s but %d pending entry orders found, proceeding",
            config.entry_tif,
            len(pending_entries),
        )

    if state_db.is_kill_switch_on():
        logger.warning("Kill switch active. Continuing protective polling.")

    state_db.add_run_log(
        run_id=run_id,
        run_date=trade_date,
        phase="poll",
    )

    counts = {
        "filled": 0,
        "stops_placed": 0,
        "unprotected": 0,
        "still_pending": 0,
    }

    if not dry_run and pending_exits:
        assert alpaca_client is not None
        for row in pending_exits:
            if not _check_exit(alpaca_client, state_db, row):
                counts["unprotected"] += 1
                current = state_db.get_order_by_client_id(row["client_order_id"])
                if current is not None and current["status"] not in TERMINAL_STATUSES:
                    counts["still_pending"] += 1
    if not pending_entries:
        logger.info("Poll phase: no pending entry orders for %s", trade_date)
        state_db.complete_run_log(run_id=run_id, status="completed")
        return counts

    logger.info("Poll phase: %d pending entry orders", len(pending_entries))

    # Poll each pending order
    orders_to_poll = []
    pending_per_ticker = Counter(row["ticker"] for row in pending_entries)
    for order_row in pending_entries:
        alpaca_id = order_row.get("alpaca_order_id")
        recovered_buy = None
        if not alpaca_id:
            if dry_run:
                continue
            assert alpaca_client is not None
            try:
                recovered_buy = _resolve_pending_buy(alpaca_client, state_db, order_row)
                alpaca_id = recovered_buy["id"]
            except Exception as exc:
                halt_and_alert(state_db, order_row["ticker"], exc, 0, 0, order_row["qty"])
                counts["still_pending"] += 1
                continue
        orders_to_poll.append(
            {
                "alpaca_order_id": alpaca_id,
                "db_order_id": order_row["order_id"],
                "ticker": order_row["ticker"],
                "planned_stop_price": order_row.get("planned_stop_price"),
                "entry_date": order_row["trade_date"],
                "observed_qty": order_row["filled_qty"],
                "resume_protection": order_row["status"] == "protection_pending",
                "recovered_buy": recovered_buy,
                "qty": order_row["qty"],
            }
        )

    if dry_run:
        logger.info("[DRY RUN] Would poll %d orders", len(orders_to_poll))
        state_db.complete_run_log(run_id=run_id, status="completed")
        return counts

    assert alpaca_client is not None
    client: AlpacaClient = alpaca_client

    # Poll for fills
    fill_results = _poll_orders(
        client,
        state_db,
        orders_to_poll,
        dry_run=False,
        poll_timeout=poll_timeout,
    )

    unprotected_tickers = []

    for item in orders_to_poll:
        alpaca_id = item["alpaca_order_id"]
        ticker = item["ticker"]
        planned_stop = item["planned_stop_price"]

        if alpaca_id not in fill_results:
            counts["still_pending"] += 1
            continue

        result = fill_results[alpaca_id]
        if result.get("status") != "filled" and _parse_fill_qty(result) <= 0:
            continue

        counts["filled"] += 1
        fill_price = _parse_fill_price(result, f"poll/{ticker}")
        if fill_price is None:
            continue  # Defer — will be picked up next poll
        filled_qty = _parse_fill_qty(result)

        entry_date = item["entry_date"]
        # Legacy attached orders may still be pending at rollout. Never
        # submit a second sell while a broker-managed leg could exist.
        if result.get("legs") or result.get("order_class") in ("oto", "bracket"):
            legs = [
                leg
                for leg in (result.get("legs") or [])
                if leg.get("side") == "sell" and leg.get("type") in ("stop", "stop_limit")
            ]
            attached = None
            if (
                len(legs) == 1
                and legs[0].get("status") in ("new", "accepted")
                and str(legs[0].get("qty")) == str(filled_qty)
            ):
                attached = legs[0].get("id")
            if attached:
                counts["stops_placed"] += 1
            else:
                halt_and_alert(
                    state_db,
                    ticker,
                    ValueError("Unverified attached stop"),
                    filled_qty,
                    fill_price,
                    item["qty"],
                )
                counts["unprotected"] += 1
                unprotected_tickers.append(ticker)
            _ensure_position_recorded(
                state_db,
                ticker,
                entry_date,
                fill_price,
                item["qty"],
                filled_qty,
                planned_stop,
                None,
                attached,
            )
            state_db.update_order_status(item["db_order_id"], result["status"])
            continue

        # Check if GTC stop already exists (idempotent)
        stop_client_id = f"{entry_date}_{ticker}_stop_sell"
        existing_stop = state_db.get_order_by_client_id(stop_client_id)
        try:
            if pending_per_ticker[ticker] > 1 or any(
                p["ticker"] == ticker
                and (p["entry_date"] != entry_date or p["actual_shares"] != filled_qty)
                for p in state_db.get_open_positions()
            ):
                raise ValueError("Broker balance cannot be attributed to a single entry")
            if (
                entry_date != trade_date
                or item["resume_protection"]
                or item.get("was_recovered")
                or state_db.is_kill_switch_on()
            ):
                _verify_recovered_holding(client, ticker, filled_qty)
            if existing_stop and (
                existing_stop["status"] in ("filled", "partially_filled")
                or existing_stop.get("filled_qty")
            ):
                raise ValueError("Prior stop has executed shares")
            if (
                item["resume_protection"]
                and existing_stop
                and existing_stop["status"] in TERMINAL_STATUSES
            ):
                raise ValueError("Check earlier stop and retry before resuming protection")
            if item["resume_protection"] or (
                existing_stop and existing_stop["status"] not in TERMINAL_STATUSES
            ):
                # A restart can occur on either side of the local stop write.
                # The broker may have filled or canceled a once-active stop.
                prior_stop = client.get_order_by_client_id(stop_client_id)
                if prior_stop is not None or existing_stop:
                    if not prior_stop or not _confirmed_stop(
                        prior_stop, stop_client_id, ticker, filled_qty, planned_stop
                    ):
                        raise ValueError("Unable to verify previously submitted stop")
                    if existing_stop:
                        if prior_stop["id"] != existing_stop["alpaca_order_id"]:
                            raise ValueError("Previously submitted stop ID mismatch")
                    else:
                        state_db.add_order(
                            client_order_id=stop_client_id,
                            ticker=ticker,
                            side="sell",
                            intent="stop",
                            trade_date=entry_date,
                            qty=filled_qty,
                            run_id=run_id,
                            alpaca_order_id=prior_stop["id"],
                        )
                        existing_stop = state_db.get_order_by_client_id(stop_client_id)
        except Exception as exc:
            halt_and_alert(state_db, ticker, exc, filled_qty, fill_price, item["qty"])
            counts["unprotected"] += 1
            unprotected_tickers.append(ticker)
            continue
        if existing_stop:
            existing_status = existing_stop.get("status", "")
            if existing_status not in TERMINAL_STATUSES:
                # Stop order is still active — no need to re-place
                logger.info(
                    "GTC stop already exists for %s (status=%s, idempotent skip)",
                    ticker,
                    existing_status,
                )
                counts["stops_placed"] += 1
                _ensure_position_recorded(
                    state_db,
                    ticker,
                    entry_date,
                    fill_price,
                    item["qty"],
                    filled_qty,
                    planned_stop,
                    stop_client_id,
                )
                state_db.update_order_status(item["db_order_id"], result["status"])
                continue
            else:
                # Stop was canceled/rejected/expired — need to re-place
                logger.warning(
                    "Existing stop for %s has terminal status '%s', re-placing",
                    ticker,
                    existing_status,
                )
                # Use a new client_order_id to avoid UNIQUE constraint
                stop_client_id = f"{entry_date}_{ticker}_stop_sell_retry"

        # Check planned_stop_price
        if planned_stop is None or not math.isfinite(planned_stop) or planned_stop <= 0:
            halt_and_alert(
                state_db,
                ticker,
                ValueError("Invalid planned stop"),
                filled_qty,
                fill_price,
                item["qty"],
            )
            logger.critical(
                "UNPROTECTED POSITION: planned_stop_price is NULL for %s",
                ticker,
            )
            counts["unprotected"] += 1
            unprotected_tickers.append(ticker)
            # Still record position but without stop
            _ensure_position_recorded(
                state_db,
                ticker,
                entry_date,
                fill_price,
                item["qty"],
                filled_qty,
                0.0,
                None,
            )
            state_db.update_order_status(item["db_order_id"], result["status"])
            continue

        # Place GTC stop
        try:
            stop_order = client.place_order(
                symbol=ticker,
                qty=filled_qty,
                side="sell",
                type="stop",
                time_in_force="gtc",
                stop_price=planned_stop,
                client_order_id=stop_client_id,
            )
            if stop_order.get("status") in TERMINAL_STATUSES:
                raise ValueError("Protective order not active")
            stop_order_id = stop_order["id"]
            state_db.add_order(
                client_order_id=stop_client_id,
                ticker=ticker,
                side="sell",
                intent="stop",
                trade_date=entry_date,
                qty=filled_qty,
                run_id=run_id,
                alpaca_order_id=stop_order_id,
            )
            counts["stops_placed"] += 1
            logger.info(
                "Placed GTC stop for %s: %s @ %.2f",
                ticker,
                stop_order_id,
                planned_stop,
            )
        except Exception as e:
            if _is_duplicate_order_error(e):
                logger.warning("Duplicate stop order for %s (idempotent): %s", ticker, e)
                try:
                    existing = client.get_order_by_client_id(stop_client_id)
                except Exception:
                    existing = None
                if existing and _confirmed_stop(
                    existing, stop_client_id, ticker, filled_qty, planned_stop
                ):
                    stop_order_id = existing["id"]
                    state_db.add_order(
                        client_order_id=stop_client_id,
                        ticker=ticker,
                        side="sell",
                        intent="stop",
                        trade_date=entry_date,
                        qty=filled_qty,
                        run_id=run_id,
                        alpaca_order_id=stop_order_id,
                    )
                    counts["stops_placed"] += 1
                else:
                    logger.error(
                        "Duplicate error but stop not found on Alpaca for %s",
                        ticker,
                    )
                    halt_and_alert(state_db, ticker, e, filled_qty, fill_price, item["qty"])
                    counts["unprotected"] += 1
                    unprotected_tickers.append(ticker)
            else:
                logger.critical(
                    "FAILED to place stop for %s: %s — ACTIVATING KILL SWITCH",
                    ticker,
                    e,
                )
                halt_and_alert(state_db, ticker, e, filled_qty, fill_price, item["qty"])
                counts["unprotected"] += 1
                unprotected_tickers.append(ticker)

        # Record position
        _ensure_position_recorded(
            state_db,
            ticker,
            entry_date,
            fill_price,
            item["qty"],
            filled_qty,
            planned_stop,
            stop_client_id if ticker not in unprotected_tickers else None,
        )
        state_db.update_order_status(item["db_order_id"], result["status"])

    # Final summary
    if counts["still_pending"] > 0:
        logger.warning(
            "Poll phase: %d orders still pending after timeout",
            counts["still_pending"],
        )

    if unprotected_tickers:
        logger.critical(
            "UNFILLED STOPS: %d UNPROTECTED POSITION(S): %s — manual stop placement required",
            len(unprotected_tickers),
            ", ".join(unprotected_tickers),
        )

    state_db.complete_run_log(
        run_id=run_id,
        status="completed",
        entries_count=counts["filled"],
    )

    logger.info(
        "Poll phase complete: filled=%d stops=%d unprotected=%d pending=%d",
        counts["filled"],
        counts["stops_placed"],
        counts["unprotected"],
        counts["still_pending"],
    )
    return counts


def _ensure_position_recorded(
    state_db: StateDB,
    ticker: str,
    trade_date: str,
    fill_price: float,
    target_shares: int,
    actual_shares: int,
    stop_price: float | None,
    stop_client_id: str | None,
    attached_stop_id: str | None = None,
) -> None:
    """Record position if not already exists (idempotent)."""
    existing = state_db.get_open_position_by_ticker_date(ticker, trade_date)
    if existing:
        return  # Already recorded

    # Look up stop order ID if available
    stop_order_id = attached_stop_id
    if stop_client_id:
        stop_order = state_db.get_order_by_client_id(stop_client_id)
        if stop_order:
            stop_order_id = stop_order.get("alpaca_order_id")

    state_db.add_position(
        ticker=ticker,
        entry_date=trade_date,
        entry_price=fill_price,
        target_shares=target_shares,
        actual_shares=actual_shares,
        invested=fill_price * actual_shares,
        stop_price=stop_price or 0.0,
        stop_order_id=stop_order_id,
        score=None,
        grade=None,
        grade_source=None,
        report_date=None,
        company_name=None,
        gap_size=None,
    )
    logger.info(
        "Recorded position: %s %d shares @ %.2f",
        ticker,
        actual_shares,
        fill_price,
    )


def main() -> None:
    """CLI entry point for executor."""
    parser = argparse.ArgumentParser(
        description="Execute trade signals via Alpaca API",
    )
    parser.add_argument(
        "--signals-file",
        default=None,
        help="Path to signals JSON file (required for place/all phases)",
    )
    parser.add_argument(
        "--state-db",
        default="live/state.db",
        help="Path to SQLite state DB",
    )
    parser.add_argument(
        "--manifest",
        default=CANONICAL_MANIFEST_PATH,
        help="Path to run_manifest.json for verification",
    )
    parser.add_argument(
        "--phase",
        choices=["place", "poll", "all"],
        default="all",
        help="Execution phase: place (A-D), poll (fill check + stops), all (A-E)",
    )
    parser.add_argument(
        "--trade-date",
        default=None,
        help="Trade date (YYYY-MM-DD). Defaults to current ET date.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Log actions without executing",
    )
    parser.add_argument(
        "--skip-time-check",
        action="store_true",
        help="Bypass entry time guard (for testing)",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Verbose logging",
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
    )

    config = LiveConfig.from_manifest(args.manifest)

    # OPG + all → error
    if config.entry_tif == "opg" and args.phase == "all":
        logger.error(
            "OPG mode is incompatible with --phase all. "
            "Use --phase place and --phase poll separately for OPG mode."
        )
        sys.exit(6)

    config.verify_against_manifest(args.manifest)
    logger.info("Manifest verification passed: %s", args.manifest)

    # Resolve trade_date
    trade_date = args.trade_date or datetime.now(ET).strftime("%Y-%m-%d")

    # Resolve API keys (not required for dry-run)
    api_key = resolve_api_key("ALPACA_API_KEY", "alpaca")
    secret_key = resolve_api_key("ALPACA_SECRET_KEY", "alpaca")

    if not args.dry_run and (not api_key or not secret_key):
        logger.critical("Alpaca API keys not found")
        sys.exit(1)

    alpaca_client = None
    if api_key and secret_key:
        alpaca_client = AlpacaClient(
            api_key=api_key,
            secret_key=secret_key,
            base_url=config.alpaca_base_url,
        )

    state_db = StateDB(args.state_db)

    try:
        if args.phase == "poll":
            # Poll phase: DB-driven, no signals file needed
            if not alpaca_client and not args.dry_run:
                logger.critical("Alpaca API keys required for poll phase")
                sys.exit(1)
            run_id = _generate_run_id(trade_date)
            logger.info(
                "Starting execution: run_id=%s trade_date=%s phase=%s",
                run_id,
                trade_date,
                args.phase,
            )
            if args.dry_run:
                logger.info("DRY RUN mode — no orders will be placed")
            execute_poll_phase(
                config=config,
                state_db=state_db,
                alpaca_client=alpaca_client,
                trade_date=trade_date,
                run_id=run_id,
                dry_run=args.dry_run,
            )
        else:
            # Place or all phase: signals file required
            if not args.signals_file:
                logger.critical("--signals-file is required for --phase %s", args.phase)
                sys.exit(1)

            with open(args.signals_file) as f:
                signals = json.load(f)
            signals["_source_file"] = args.signals_file

            # Use trade_date from signals if available, else from args
            if not args.trade_date:
                trade_date = signals.get("trade_date", trade_date)

            # Generate run_id AFTER trade_date is finalized
            run_id = _generate_run_id(trade_date)
            logger.info(
                "Starting execution: run_id=%s trade_date=%s phase=%s",
                run_id,
                trade_date,
                args.phase,
            )
            if args.dry_run:
                logger.info("DRY RUN mode — no orders will be placed")

            execute_signals(
                config=config,
                state_db=state_db,
                alpaca_client=alpaca_client,
                signals=signals,
                trade_date=trade_date,
                run_id=run_id,
                dry_run=args.dry_run,
                skip_time_check=args.skip_time_check,
                skip_poll=(args.phase == "place"),
            )
    except KillSwitchError:
        sys.exit(3)
    except StrategyMismatchError:
        sys.exit(5)


if __name__ == "__main__":
    main()
