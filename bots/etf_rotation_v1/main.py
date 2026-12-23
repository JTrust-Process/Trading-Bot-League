"""bots/etf_rotation_v1/main.py — entry point.

GitHub Actions runs this once per scheduled trigger. The bot:

  1. Loads state.json (last target set + paper capital).
  2. Starts a League run; heartbeat 'starting'.
  3. Fetches SPY bars from Public.com via league_core.public_bars.
  4. Derives the regime and target allocation via strategy.derive_plan.
  5. If target set differs from last_target_set: rebalance.
       - Close any open positions for symbols NOT in the new target.
       - Open positions for symbols in the new target (equal-weight $).
       All trades are simulated at the latest bar close. is_paper=True.
  6. Heartbeat 'idle' / end run.
  7. Save state.json.

No live order placement. No real money. Read-only against Public's bars
endpoint; write-only against the League Supabase project. Any unreachable
dependency (Public auth, Public bars, Supabase) is logged and the cycle
exits cleanly so the next cron run can try again.
"""

from __future__ import annotations

import os
import sys
import traceback
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

# Local imports — execute load_dotenv FIRST so all subsequent os.getenv reads
# see the .env file values when running locally.
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass  # GHA injects env vars directly; .env loading is optional

# Make the repo root importable so `from league_core...` and `from bots...` work.
# main.py lives at bots/etf_rotation_v1/main.py, so the root is 2 parents up.
_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.abspath(os.path.join(_HERE, "..", ".."))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from league_core import status as league
from league_core import common
from league_core import risk
from league_core.public_api import equities
from league_core.public_bars import get_public_bars, latest_close
from bots.etf_rotation_v1 import strategy
from bots.etf_rotation_v1 import state as bot_state


# ── Config (env-driven) ─────────────────────────────────────────────────────


# Env helpers consolidated into league_core.common 2026-07-25 — this exact
# body existed here, in state.py, and in short_watchlist_v1/main.py.
_env_float = common.env_float


PAPER_CAPITAL_DEFAULT = _env_float("ETF_PAPER_CAPITAL", 1000.0)
BARS_PERIOD = os.getenv("ETF_BARS_PERIOD", "YEAR")  # YEAR ≈ 252 daily bars → enough for SMA(50)


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ── Helpers ─────────────────────────────────────────────────────────────────


def _fetch_close(symbol: str) -> Optional[float]:
    """Fetch latest close for a single ETF. None on failure."""
    bars = get_public_bars(symbol, period=BARS_PERIOD)
    if not bars:
        return None
    return latest_close(bars)


def _close_position(
    run_id: Optional[str],
    symbol: str,
    qty: float,
    entry_price: float,
    exit_price: float,
    reason: str,
) -> Tuple[float, float]:
    """Simulate a SELL — close the open bot_position and log a bot_trade.
    Returns (pnl_usd, pnl_pct)."""
    pnl_usd = (exit_price - entry_price) * qty
    pnl_pct = ((exit_price / entry_price) - 1.0) if entry_price > 0 else 0.0
    league.log_trade(
        symbol=symbol,
        side="SELL",
        asset_class="etf",
        quantity=qty,
        price=exit_price,
        amount_usd=exit_price * qty,
        pnl_usd=pnl_usd,
        pnl_pct=pnl_pct,
        reason=reason,
        strategy="etf_rotation_v1",
        is_paper=True,
        run_id=run_id,
    )
    league.close_position(
        symbol=symbol,
        exit_price=exit_price,
        exit_at=_utcnow_iso(),
        pnl_usd=pnl_usd,
        pnl_pct=pnl_pct,
        close_reason=reason,
    )
    return pnl_usd, pnl_pct


def _open_position(
    run_id: Optional[str],
    symbol: str,
    dollars: float,
    price: float,
    reason: str,
) -> float:
    """Simulate a BUY — log a bot_trade and create an open bot_position.
    Returns the qty actually allocated (may be 0 if price unavailable)."""
    if price <= 0 or dollars <= 0:
        return 0.0
    qty = dollars / price
    league.log_trade(
        symbol=symbol,
        side="BUY",
        asset_class="etf",
        quantity=qty,
        price=price,
        amount_usd=dollars,
        reason=reason,
        strategy="etf_rotation_v1",
        is_paper=True,
        run_id=run_id,
    )
    league.upsert_position(
        symbol=symbol,
        asset_class="etf",
        status="open",
        quantity=qty,
        entry_price=price,
        entry_at=_utcnow_iso(),
        amount_usd=dollars,
        is_paper=True,
    )
    return qty


# ── Live order helpers ──────────────────────────────────────────────────────
#
# Used only when bot_registry.mode='live'. Each wraps:
#   1. risk.preflight()              — refusal logs RISK_REFUSED, returns None
#   2. equities.place_market_*()     — failures log ORDER_FAILED, return None
#   3. equities.get_fill_price()     — None fallback to bar close (estimated)
#   4. league.log_trade + position   — write the resulting REAL trade row
#
# Dry-run semantics: when PUBLIC_DRY_RUN=1 is set, equities returns a fake
# success with response.dry_run=true. We propagate that through to
# metadata.dry_run so dashboards/queries can filter it out separately from
# paper trades. The bot still updates bot_positions as if the order filled
# so subsequent cycles see consistent state — the same pattern as paper.


# ── Ledger write failures and the pre-BUY holdings guard (added 2026-12-23,
#    independent re-check R1) ────────────────────────────────────────────
#
# Reproduced in simulation: when bot_positions writes failed, a filled SGOV
# BUY left no open row, the next hourly cycle saw "nothing held" and bought
# $100 again: 4 cycles, 4 buys, every run reported success. With bot_trades
# writes failing too the daily trade cap never counted them (7 in 7 hours).
# A BUY whose POST timed out after Public accepted it was likewise treated
# as failed and bought again each hour.
#
# Two changes:
#   * every ledger write on the live path is checked; a failed write is an
#     error (LEDGER_WRITE_FAILED) and the run is not a success;
#   * before any live BUY the account's actual holding is compared with the
#     ledger. If the account already holds the symbol beyond what the ledger
#     records (a fill the ledger lost, an order whose answer was lost, or
#     shares held for another reason), the BUY is refused (HOLDING_UNTRACKED)
#     until a person reconciles. An unreadable holding also refuses.

_WRITE_FAILURES = [0]


def _ledger_write(ok: Optional[bool], what: str, symbol: str,
                  run_id: Optional[str]) -> bool:
    """Record a failed live ledger write. `ok` is the writer's return value."""
    if ok is False:
        _WRITE_FAILURES[0] += 1
        print(f"[etf]   LEDGER WRITE FAILED: {what} {symbol}")
        league.log_event(
            "LEDGER_WRITE_FAILED", symbol=symbol,
            message=f"{what} failed; ledger may not match the account",
            metadata={"write": what}, run_id=run_id,
        )
        return False
    return True


def _take_write_failures() -> int:
    n = _WRITE_FAILURES[0]
    _WRITE_FAILURES[0] = 0
    return n


def _is_live_lot(pos: Optional[dict]) -> bool:
    """A row that records shares a real order bought (not paper, not dry run)."""
    if not pos or pos.get("is_paper") is not False:
        return False
    meta = pos.get("metadata") or {}
    return not (isinstance(meta, dict) and meta.get("dry_run"))


def _buy_holdings_guard(run_id: Optional[str], symbol: str) -> bool:
    """True when a live BUY of `symbol` may proceed (see block comment)."""
    if equities._is_dry_run(None):  # noqa: SLF001 - no account in dry run
        return True
    read_ok, pos = league.read_open_position(symbol)
    if not read_ok:
        league.log_event("LEDGER_READ_FAILED", symbol=symbol,
                         message="open row unreadable; BUY refused", run_id=run_id)
        print(f"[etf]   BUY {symbol} refused: ledger row unreadable")
        return False
    ledger_qty = float(pos.get("quantity") or 0.0) if _is_live_lot(pos) else 0.0
    held = equities.get_held_quantity(symbol)
    if held is None:
        league.log_event("HOLDINGS_UNKNOWN", symbol=symbol,
                         message="could not read the account's holding; BUY refused",
                         run_id=run_id)
        print(f"[etf]   BUY {symbol} refused: holding unknown")
        return False
    if float(held) - ledger_qty > _DUST_QTY:
        league.log_event(
            "HOLDING_UNTRACKED", symbol=symbol,
            message=(f"account holds {held} but the ledger records {ledger_qty}; "
                     f"BUY refused until reconciled"),
            metadata={"held_qty": held, "ledger_qty": ledger_qty}, run_id=run_id,
        )
        print(f"[etf]   BUY {symbol} refused: account holds {held}, ledger {ledger_qty}")
        return False
    return True


def _submission_unknown(run_id: Optional[str], symbol: str, side: str,
                        result: dict) -> Optional[dict]:
    """The POST got no usable answer but may have reached Public. Look the
    order up; return its outcome if Public knows it, else None (caller then
    records the order as pending so nothing is resubmitted)."""
    order_id = result.get("order_id")
    league.log_event(
        "ORDER_SUBMISSION_UNKNOWN", symbol=symbol,
        message=f"{side} {order_id}: {result.get('error')}; checking with Public",
        metadata={"order_id": order_id, "status_code": result.get("status_code")},
        run_id=run_id,
    )
    print(f"[etf]   {side} {symbol} submission unknown ({result.get('error')}); looking up {order_id}")
    return equities.get_order_outcome(str(order_id))


# ── Saved before sending (added round 3d) ────────────────────────────────
#
# A live order is written to its bot_positions row (metadata.pending_order)
# BEFORE the POST, so a run that dies after the POST leaves a record the
# next cycle looks up (_reconcile_pending_orders) instead of a gap that
# could resend. For a BUY with no open row a zero-quantity placeholder row
# carries it. If the write fails, nothing is sent. If Public then refuses
# the order outright, the record is removed again.

def _presubmit(run_id: Optional[str], symbol: str, side: str, order_id: str,
               pos: Optional[dict], submitted_qty: Optional[float]) -> bool:
    meta = {k: v for k, v in ((pos or {}).get("metadata") or {}).items()}
    meta["pending_order"] = {"order_id": order_id, "side": side, "booked_qty": 0.0,
                             "submitted_qty": submitted_qty, "since": _utcnow_iso(),
                             "lookup_failures": 0, "presubmit": True}
    if pos:
        q = float(pos.get("quantity") or 0.0)
        ok = league.upsert_position(
            symbol=symbol, asset_class="etf", status="open", quantity=q,
            entry_price=pos.get("entry_price"), amount_usd=pos.get("amount_usd"),
            is_paper=bool(pos.get("is_paper", False)), metadata=meta)
    else:
        ok = league.upsert_position(
            symbol=symbol, asset_class="etf", status="open", quantity=0.0,
            entry_at=_utcnow_iso(), amount_usd=0.0, is_paper=False, metadata=meta)
    if ok is False:
        league.log_event("ORDER_NOT_SENT", symbol=symbol,
                         message=f"{side} {order_id}: order record could not be saved; not sent",
                         run_id=run_id)
        print(f"[etf]   {side} {symbol} not sent: order record could not be saved")
        return False
    return True


def _presubmit_undo(run_id: Optional[str], symbol: str, side: str,
                    pos: Optional[dict]) -> None:
    """Public refused the order (or it was never sent): remove the record."""
    if pos:
        ok = league.upsert_position(
            symbol=symbol, asset_class="etf", status="open",
            quantity=float(pos.get("quantity") or 0.0), entry_price=pos.get("entry_price"),
            amount_usd=pos.get("amount_usd"), is_paper=bool(pos.get("is_paper", False)),
            metadata={k: v for k, v in (pos.get("metadata") or {}).items()
                      if k != "pending_order"})
    else:
        ok = league.close_position(symbol=symbol, exit_at=_utcnow_iso(), pnl_usd=0.0,
                                   pnl_pct=0.0, close_reason="order_not_sent")
    _ledger_write(ok, "bot_positions undo pending", symbol, run_id)


def _live_open_position(
    run_id: Optional[str],
    symbol: str,
    dollars: float,
    fallback_price: float,
    reason: str,
) -> Optional[float]:
    """Place a real market BUY for `dollars` of `symbol`. Returns the filled
    quantity when the order FILLED, None otherwise (risk refused, order
    failed, rejected, partly filled or still working: see _apply_order_outcome).

    fallback_price is the bar close: used as the booked price only when
    Public reports a fill without an average price (flagged as estimated),
    and in dry-run mode where no real order exists."""
    if not _buy_holdings_guard(run_id, symbol):
        return None
    ok, reason_code = risk.preflight(action="BUY", symbol=symbol, amount_usd=dollars)
    if not ok:
        league.log_event(
            "RISK_REFUSED", symbol=symbol, message=reason_code,
            metadata={"action": "BUY", "amount_usd": dollars}, run_id=run_id,
        )
        print(f"[etf]   BUY {symbol} refused by risk: {reason_code}")
        return None

    live = not equities._is_dry_run(None)  # noqa: SLF001
    row: Optional[dict] = None
    if live:
        read_ok, row = league.read_open_position(symbol)
        if not read_ok:
            return None
    sent: list = []

    def _before_send(order_id: str) -> bool:
        if not live:
            return True
        ok = _presubmit(run_id, symbol, "BUY", order_id, row, None)
        if ok:
            sent.append(order_id)
        return ok

    result = equities.place_market_buy(symbol, dollars, before_send=_before_send)
    row_meta = (row or {}).get("metadata") or None
    row_qty = float((row or {}).get("quantity") or 0.0)
    if not result["ok"] and result.get("submission_unknown") and result.get("order_id"):
        outcome = _submission_unknown(run_id, symbol, "BUY", result)
        _apply_order_outcome(
            run_id, symbol, side="BUY", order_id=str(result["order_id"]),
            outcome=outcome, booked_qty=0.0, position_qty=row_qty,
            entry_price=(row or {}).get("entry_price"),
            fallback_price=fallback_price, reason=reason, submitted_qty=None,
            pre_trade=result.get("pre_trade") or {}, pos_metadata=row_meta,
        )
        if outcome["outcome"] == equities.OUTCOME_FILLED and outcome["terminal"]:
            return outcome["filled_quantity"]
        return None
    if not result["ok"]:
        if sent:
            _presubmit_undo(run_id, symbol, "BUY", row)
        league.log_event(
            "ORDER_FAILED", symbol=symbol,
            message=str(result.get("error") or "unknown"),
            metadata={
                "action":      "BUY",
                "order_id":    result.get("order_id"),
                "status_code": result.get("status_code"),
            },
            run_id=run_id,
        )
        print(f"[etf]   BUY {symbol} order failed: {result.get('error')}")
        return None

    order_id = result["order_id"]
    pre_trade = result.get("pre_trade") or {}

    if bool((result.get("response") or {}).get("dry_run")):
        # Dry run: no real order exists, so there is no outcome to ask for.
        # Unchanged behaviour: book as if filled at the bar close, flagged.
        if not fallback_price or fallback_price <= 0:
            league.log_event(
                "ORDER_FAILED", symbol=symbol,
                message="no_fill_price_and_no_fallback",
                metadata={"order_id": order_id}, run_id=run_id,
            )
            return None
        qty = dollars / fallback_price
        league.log_trade(
            symbol=symbol, side="BUY", asset_class="etf",
            quantity=qty, price=fallback_price, amount_usd=dollars,
            reason=reason, strategy="etf_rotation_v1",
            is_paper=False, order_id=order_id, run_id=run_id,
            metadata={"fill_price_estimated": True, "dry_run": True,
                      "pre_trade": pre_trade},
        )
        league.upsert_position(
            symbol=symbol, asset_class="etf", status="open",
            quantity=qty, entry_price=fallback_price, entry_at=_utcnow_iso(),
            amount_usd=dollars, is_paper=False, metadata={"dry_run": True},
        )
        return qty

    outcome = equities.get_order_outcome(order_id)
    done = _apply_order_outcome(
        run_id, symbol, side="BUY", order_id=order_id, outcome=outcome,
        booked_qty=0.0, position_qty=row_qty, entry_price=(row or {}).get("entry_price"),
        fallback_price=fallback_price, reason=reason,
        submitted_qty=None, pre_trade=pre_trade, pos_metadata=row_meta,
    )
    return outcome["filled_quantity"] if done else None


# ── Live exit guard (added 2026-12-23, review F1/F5) ─────────────────────
#
# The live SELL used to take its quantity from the bot_positions row and
# nothing else. Two consequences, both reproduced:
#   F1  a PAPER row (is_paper=true, e.g. the 2026-05-21 basket opened before
#       the bot had a live order path) was sold as a real order; where the
#       account held the same symbol for another reason, those shares went.
#   F5  the quantity was never checked against the broker or the row's own
#       recorded value: a row with its quantity inflated 100x sold $24,900.
# A live exit now requires a live (is_paper=false) row whose quantity is
# consistent with its recorded amount, and sells at most what the account
# holds. Anything else is refused with an event and counted as an error, so
# the rebalance halts (F3) until the ledger is reconciled by a person.

_LEDGER_VALUE_TOLERANCE = 0.05   # quantity x entry may exceed amount_usd by 5%


def _live_exit_quantity(run_id: Optional[str], symbol: str, pos: dict,
                        recorded_qty: float, entry_price: float) -> Optional[float]:
    """Quantity a live exit may sell for this row, or None to refuse."""
    def refuse(event: str, message: str, **meta) -> None:
        league.log_event(event, symbol=symbol, message=message,
                         metadata={"recorded_qty": recorded_qty, **meta},
                         run_id=run_id)
        print(f"[etf]   SELL {symbol} refused: {event} {message}")

    if pos.get("is_paper") is not False:
        refuse("PAPER_LOT_REFUSED",
               f"open row is_paper={pos.get('is_paper')!r}; a live order may only "
               f"exit a live lot. Reconcile the ledger.")
        return None
    meta = pos.get("metadata") or {}
    if isinstance(meta, dict) and meta.get("dry_run") and \
            not equities._is_dry_run(None):  # noqa: SLF001
        # Re-check R6 (2026-12-23): rows opened by a PUBLIC_DRY_RUN cycle are
        # stored is_paper=false with metadata.dry_run=true. No real order
        # bought them, so a real SELL against them would sell other shares.
        refuse("DRY_RUN_LOT_REFUSED",
               "open row was opened by a dry run (metadata.dry_run); a real "
               "order may only exit a lot a real order bought. Reconcile the ledger.")
        return None
    if not equities._is_dry_run(None) and not (  # noqa: SLF001
            isinstance(meta, dict) and meta.get("fill_order_ids")):
        # Round 3d: one rule for every bot. A quantity is the bot's only
        # after Public reported it FILLED for the bot's own order id. Rows
        # written before this change (or by hand) carry no such proof.
        refuse("LEDGER_UNCONFIRMED",
               "open row has no confirmed fill of the bot's own BUY order "
               "(metadata.fill_order_ids); reconcile it with Public first.")
        return None
    amount = pos.get("amount_usd")
    try:
        amount_f = float(amount) if amount is not None else None
    except (TypeError, ValueError):
        amount_f = None
    implied = float(recorded_qty) * float(entry_price)
    if amount_f is None or amount_f <= 0 or \
            implied > amount_f * (1.0 + _LEDGER_VALUE_TOLERANCE) + 0.01:
        refuse("LEDGER_INCONSISTENT",
               f"quantity x entry = ${implied:.2f} vs recorded amount_usd {amount!r}",
               amount_usd=amount, entry_price=entry_price)
        return None
    if equities._is_dry_run(None):  # noqa: SLF001 - no account to read in dry run
        held = float(recorded_qty)
    else:
        held = equities.get_held_quantity(symbol)
    if held is None:
        refuse("HOLDINGS_UNKNOWN", "could not read the account's holding")
        return None
    sell_qty = min(float(recorded_qty), float(held))
    if equities.format_equity_quantity(sell_qty) is None:
        refuse("NOT_HELD", f"account holds {held}; nothing sellable",
               held_qty=held)
        return None
    if sell_qty < float(recorded_qty) - 1e-9:
        league.log_event(
            "SELL_CAPPED_TO_HOLDINGS", symbol=symbol,
            message=f"ledger {recorded_qty} > held {held}; selling {sell_qty}",
            metadata={"recorded_qty": recorded_qty, "held_qty": held},
            run_id=run_id,
        )
    return sell_qty


def _live_close_position(
    run_id: Optional[str],
    symbol: str,
    qty: float,
    entry_price: float,
    fallback_exit_price: float,
    reason: str,
    *,
    recorded_qty: Optional[float] = None,
    pos_metadata: Optional[dict] = None,
) -> Optional[Tuple[float, float]]:
    """Place a real market SELL of `qty` shares of `symbol`. Returns
    (pnl_usd, pnl_pct) when the order FILLED and the position is closed;
    None otherwise (risk refused, order failed, rejected, partly filled or
    still working).

    `recorded_qty` is the quantity on the open bot_positions row (defaults
    to `qty`). It can exceed `qty` when the sell is capped below the ledger
    quantity; whatever the order fills is booked against that row."""
    recorded = float(recorded_qty) if recorded_qty is not None else float(qty)
    notional_for_risk = float(qty) * float(fallback_exit_price)
    ok, reason_code = risk.preflight(action="SELL", symbol=symbol,
                                     amount_usd=notional_for_risk)
    if not ok:
        league.log_event(
            "RISK_REFUSED", symbol=symbol, message=reason_code,
            metadata={"action": "SELL", "quantity": qty}, run_id=run_id,
        )
        print(f"[etf]   SELL {symbol} refused by risk: {reason_code}")
        return None

    live = not equities._is_dry_run(None)  # noqa: SLF001
    sent: list = []
    row = {"quantity": recorded, "entry_price": entry_price, "is_paper": False,
           "amount_usd": recorded * entry_price, "metadata": dict(pos_metadata or {})}

    def _before_send(order_id: str) -> bool:
        if not live:
            return True
        ok = _presubmit(run_id, symbol, "SELL", order_id, row, float(qty))
        if ok:
            sent.append(order_id)
        return ok

    result = equities.place_market_sell(symbol, qty, before_send=_before_send)
    if not result["ok"] and result.get("submission_unknown") and result.get("order_id"):
        outcome = _submission_unknown(run_id, symbol, "SELL", result)
        done = _apply_order_outcome(
            run_id, symbol, side="SELL", order_id=str(result["order_id"]),
            outcome=outcome, booked_qty=0.0, position_qty=recorded,
            entry_price=entry_price, fallback_price=fallback_exit_price,
            reason=reason, submitted_qty=float(qty),
            pre_trade=result.get("pre_trade") or {}, pos_metadata=pos_metadata,
        )
        if not done:
            return None
        px = outcome["average_price"] or fallback_exit_price
        f = outcome["filled_quantity"]
        return (((px - entry_price) * f) if entry_price > 0 else 0.0,
                ((px / entry_price) - 1.0) if entry_price > 0 else 0.0)
    if not result["ok"]:
        if sent:
            _presubmit_undo(run_id, symbol, "SELL", row)
        league.log_event(
            "ORDER_FAILED", symbol=symbol,
            message=str(result.get("error") or "unknown"),
            metadata={
                "action":      "SELL",
                "order_id":    result.get("order_id"),
                "status_code": result.get("status_code"),
            },
            run_id=run_id,
        )
        print(f"[etf]   SELL {symbol} order failed: {result.get('error')}")
        return None

    order_id = result["order_id"]
    pre_trade = result.get("pre_trade") or {}

    if bool((result.get("response") or {}).get("dry_run")):
        # Dry run: unchanged behaviour, book the full close at the bar close.
        exit_price = fallback_exit_price
        if exit_price and entry_price > 0:
            pnl_usd = (exit_price - entry_price) * qty
            pnl_pct = (exit_price / entry_price) - 1.0
        else:
            pnl_usd, pnl_pct = 0.0, 0.0
        league.log_trade(
            symbol=symbol, side="SELL", asset_class="etf",
            quantity=qty, price=exit_price,
            amount_usd=(exit_price or 0.0) * qty,
            pnl_usd=pnl_usd, pnl_pct=pnl_pct,
            reason=reason, strategy="etf_rotation_v1",
            is_paper=False, order_id=order_id, run_id=run_id,
            metadata={"fill_price_estimated": True, "dry_run": True,
                      "pre_trade": pre_trade},
        )
        league.close_position(
            symbol=symbol, exit_price=exit_price, exit_at=_utcnow_iso(),
            pnl_usd=pnl_usd, pnl_pct=pnl_pct, close_reason=reason,
        )
        return (pnl_usd, pnl_pct)

    outcome = equities.get_order_outcome(order_id)
    done = _apply_order_outcome(
        run_id, symbol, side="SELL", order_id=order_id, outcome=outcome,
        booked_qty=0.0, position_qty=recorded, entry_price=entry_price,
        fallback_price=fallback_exit_price, reason=reason,
        submitted_qty=float(qty), pre_trade=pre_trade,
        pos_metadata=pos_metadata,
    )
    if not done:
        return None
    filled = outcome["filled_quantity"]
    px = outcome["average_price"] or fallback_exit_price
    pnl_usd = (px - entry_price) * filled if entry_price > 0 else 0.0
    pnl_pct = (px / entry_price) - 1.0 if entry_price > 0 else 0.0
    return (pnl_usd, pnl_pct)


# ── Order outcome bookkeeping (added 2026-12-23, review F2/F7) ─────────────
#
# Public's HTTP 200 on POST /order confirms SUBMISSION only. Until this
# change the bot booked every accepted order as a complete fill: a sell
# that Public later rejected closed the position row and booked a profit
# or loss; the bot then stopped tracking shares it still held. Quantity
# was also booked as dollars / price instead of what actually filled.
#
# Now every live order is booked from its outcome (equities.get_order_outcome):
#   filled   -> book the filled quantity at Public's average price
#   partial  -> book the filled part; the position row keeps the rest
#   failed   -> book nothing; ORDER_NOT_FILLED
#   pending  -> book nothing yet; the row carries metadata.pending_order and
#               the next cycle resolves it before placing anything new
#               (_reconcile_pending_orders)
# A BUY that is still working gets an open row with quantity 0 so the next
# cycle does not buy the same symbol again.

_DUST_QTY = 1e-5   # below Public's 5-decimal quantity: unsellable remainder


def _apply_order_outcome(
    run_id: Optional[str],
    symbol: str,
    *,
    side: str,
    order_id: str,
    outcome: dict,
    booked_qty: float,
    position_qty: float,
    entry_price: Optional[float],
    fallback_price: Optional[float],
    reason: str,
    submitted_qty: Optional[float],
    pre_trade: Optional[dict],
    pos_metadata: Optional[dict],
) -> bool:
    """Book what `outcome` says happened beyond `booked_qty` already booked.
    Returns True only when the order FILLED completely (and, for a SELL,
    the position row is closed)."""
    status = outcome["status"]
    filled = float(outcome["filled_quantity"] or 0.0)
    new_qty = filled - float(booked_qty or 0.0)
    price = outcome["average_price"]
    estimated = price is None
    if estimated:
        price = fallback_price if fallback_price and fallback_price > 0 else None
    pending = not outcome["terminal"]
    meta = {k: v for k, v in (pos_metadata or {}).items() if k != "pending_order"}
    meta["order_status"] = status
    track = _pending_tracking(pos_metadata, order_id, outcome)
    if pending:
        meta["pending_order"] = {"order_id": order_id, "side": side,
                                 "booked_qty": filled,
                                 "submitted_qty": submitted_qty, **track}
    trade_meta = {"fill_price_estimated": estimated, "dry_run": False,
                  "order_status": status, "pre_trade": pre_trade or {}}

    if new_qty > 1e-12 and price is None:
        # Filled but no usable price at all: book nothing, keep the order
        # pending so a later cycle can price it.
        league.log_event(
            "ORDER_UNPRICED", symbol=symbol,
            message=f"{side} {order_id} filled {filled} with no price",
            metadata={"order_id": order_id, "status": status}, run_id=run_id,
        )
        meta["pending_order"] = {"order_id": order_id, "side": side,
                                 "booked_qty": booked_qty,
                                 "submitted_qty": submitted_qty, **track}
        if side == "BUY" and position_qty <= 0 and booked_qty <= 0:
            _ledger_write(league.upsert_position(symbol=symbol, asset_class="etf",
                                   status="open", quantity=0.0,
                                   entry_at=_utcnow_iso(), amount_usd=0.0,
                                   is_paper=False, metadata=meta), "bot_positions write", symbol, run_id)
        else:
            _ledger_write(league.upsert_position(symbol=symbol, asset_class="etf",
                                   status="open", quantity=position_qty,
                                   entry_price=entry_price,
                                   amount_usd=(entry_price or 0.0) * position_qty,
                                   is_paper=False, metadata=meta), "bot_positions write", symbol, run_id)
        return False

    if side == "BUY":
        # position_qty includes what this order already booked (booked_qty).
        base = max(float(position_qty or 0.0) - float(booked_qty or 0.0), 0.0)
        total = base + filled
        if filled > 0 and price is not None:
            # Round 3d: the proof a live exit accepts. A row's quantity is the
            # bot's only when it comes from Public's fills of these orders.
            ids = [i for i in (meta.get("fill_order_ids") or []) if i != order_id]
            meta["fill_order_ids"] = ids + [order_id]
        if new_qty > 1e-12:
            _book_fill(run_id, symbol, "BUY", order_id, filled, price,
                       booked_qty, None, None, reason, trade_meta)
        if total > 1e-12 or pending:
            if filled > 0 and price:
                entry = ((entry_price or 0.0) * base + filled * price) / total \
                    if base > 0 else price
            else:
                entry = entry_price
            _ledger_write(league.upsert_position(
                symbol=symbol, asset_class="etf", status="open",
                quantity=total, entry_price=entry,
                entry_at=_utcnow_iso() if base <= 0 and booked_qty <= 0 else None,
                amount_usd=(entry or 0.0) * total, is_paper=False, metadata=meta,
            ), "bot_positions write", symbol, run_id)
        elif booked_qty <= 0 and base <= 0:
            # Terminal, nothing filled. A zero-quantity placeholder row may
            # exist from an earlier pending cycle: close it as unfilled.
            _ledger_write(league.close_position(symbol=symbol, exit_at=_utcnow_iso(),
                                  pnl_usd=0.0, pnl_pct=0.0,
                                  close_reason="order_not_filled"), "bot_positions close", symbol, run_id)
    else:  # SELL
        remaining = float(position_qty or 0.0) - filled
        if new_qty > 1e-12:
            pnl_usd = ((price - entry_price) * filled) if entry_price else 0.0
            pnl_pct = ((price / entry_price) - 1.0) if entry_price else 0.0
            _book_fill(run_id, symbol, "SELL", order_id, filled, price,
                       booked_qty, pnl_usd, pnl_pct, reason, trade_meta)
        whole_order = (outcome["outcome"] == equities.OUTCOME_FILLED and (
            submitted_qty is None or filled >= float(submitted_qty) - 1e-9))
        if not pending and filled > 0 and (whole_order or remaining < _DUST_QTY):
            pnl_usd = ((price - entry_price) * filled) if entry_price else 0.0
            pnl_pct = ((price / entry_price) - 1.0) if entry_price else 0.0
            _ledger_write(league.close_position(
                symbol=symbol, exit_price=price, exit_at=_utcnow_iso(),
                pnl_usd=pnl_usd, pnl_pct=pnl_pct, close_reason=reason,
            ), "bot_positions close", symbol, run_id)
            if remaining >= _DUST_QTY:
                league.log_event(
                    "POSITION_RESIDUAL", symbol=symbol,
                    message=(f"closed after SELL filled {filled}; ledger had "
                             f"{position_qty} (difference {remaining:.8f} not "
                             f"sold)"),
                    metadata={"order_id": order_id, "recorded_qty": position_qty,
                              "filled_qty": filled}, run_id=run_id,
                )
        else:
            _ledger_write(league.upsert_position(
                symbol=symbol, asset_class="etf", status="open",
                quantity=max(remaining, 0.0), entry_price=entry_price,
                amount_usd=(entry_price or 0.0) * max(remaining, 0.0),
                is_paper=False, metadata=meta,
            ), "bot_positions write", symbol, run_id)

    if outcome["outcome"] == equities.OUTCOME_FILLED and not pending:
        return True
    event = {equities.OUTCOME_PARTIAL: "ORDER_PARTIAL",
             equities.OUTCOME_FAILED: "ORDER_NOT_FILLED",
             equities.OUTCOME_PENDING: "ORDER_PENDING"}.get(outcome["outcome"],
                                                            "ORDER_PENDING")
    league.log_event(
        event, symbol=symbol,
        message=f"{side} {order_id} status={status} filled={filled}",
        metadata={"order_id": order_id, "side": side, "status": status,
                  "filled_qty": filled, "submitted_qty": submitted_qty,
                  "reject_reason": outcome.get("reject_reason")},
        run_id=run_id,
    )
    print(f"[etf]   {side} {symbol} {event}: status={status} filled={filled}")
    return False


def _book_fill(run_id, symbol, side, order_id, filled, price, booked_qty,
               pnl_usd, pnl_pct, reason, trade_meta) -> None:
    """One bot_trades row per order, holding the order's CUMULATIVE fill
    (Public's averagePrice is the average over all fills so far)."""
    if booked_qty and booked_qty > 0:
        _ledger_write(league.update_trade_fill(
            order_id, quantity=filled, price=price, amount_usd=filled * price,
            pnl_usd=pnl_usd, pnl_pct=pnl_pct, metadata=trade_meta,
        ), "bot_trades update", symbol, run_id)
        return
    ok = league.log_trade(
        symbol=symbol, side=side, asset_class="etf",
        quantity=filled, price=price, amount_usd=filled * price,
        pnl_usd=pnl_usd, pnl_pct=pnl_pct,
        reason=reason, strategy="etf_rotation_v1", is_paper=False,
        order_id=order_id, run_id=run_id, metadata=trade_meta,
    )
    if ok is False:
        # Round 3d: a run that died after writing this order's trade row
        # left the row in place; bot_trades holds one row per order id, so
        # the insert fails. Updating that row is idempotent.
        ok = league.update_trade_fill(
            order_id, quantity=filled, price=price, amount_usd=filled * price,
            pnl_usd=pnl_usd, pnl_pct=pnl_pct, metadata=trade_meta)
    _ledger_write(ok, "bot_trades insert", symbol, run_id)


# ── Stuck orders (added 2026-12-23, re-check R5) ─────────────────────────
#
# A working order blocks new orders for its symbol (and, for this bot, the
# whole rebalance) until Public reports it finished. If Public can never
# find it, or it stays working for days, that used to mean a warning every
# hour, forever. Waiting stays the rule: resubmitting could sell twice and
# cancelling is a person's call. But after PENDING_LOOKUP_FAILURES_ESCALATE
# consecutive cycles in which Public could not find the order (default 3,
# about 3 hours), or PENDING_ORDER_ESCALATE_HOURS since it was submitted
# (default 72: a market order placed before a long weekend can legitimately
# wait that long), the cycle logs ORDER_STUCK and is FAILED, so the health
# monitor alerts a person to check the order at Public.

PENDING_LOOKUP_FAILURES_ESCALATE = int(_env_float("PENDING_LOOKUP_FAILURES_ESCALATE", 3))
PENDING_ORDER_ESCALATE_HOURS = _env_float("PENDING_ORDER_ESCALATE_HOURS", 72.0)
_STUCK = [0]


def _pending_tracking(pos_metadata: Optional[dict], order_id: str,
                      outcome: dict) -> dict:
    """since / lookup_failures for a working order, carried across cycles."""
    prev = (pos_metadata or {}).get("pending_order") if isinstance(pos_metadata, dict) else None
    same = isinstance(prev, dict) and str(prev.get("order_id")) == str(order_id)
    since = (prev.get("since") if same else None) or _utcnow_iso()
    fails = int(prev.get("lookup_failures") or 0) if same else 0
    fails = 0 if outcome.get("found") else fails + 1
    return {"since": since, "lookup_failures": fails}


def _is_stuck(track: dict) -> Optional[str]:
    if int(track.get("lookup_failures") or 0) >= PENDING_LOOKUP_FAILURES_ESCALATE:
        return f"Public could not find the order on {track['lookup_failures']} consecutive cycles"
    try:
        since = datetime.fromisoformat(str(track.get("since")))
        if since.tzinfo is None:
            since = since.replace(tzinfo=timezone.utc)
        hours = (datetime.now(timezone.utc) - since).total_seconds() / 3600.0
    except (TypeError, ValueError):
        return None
    if hours >= PENDING_ORDER_ESCALATE_HOURS:
        return f"order still working after {hours:.0f} hours"
    return None


def _reconcile_pending_orders(run_id: Optional[str]) -> Optional[int]:
    """Resolve orders a previous cycle left working (metadata.pending_order).
    Returns how many are still unresolved, or None if the ledger could not
    be read. Callers must not place new orders unless this returns 0."""
    cfg = league._config()  # noqa: SLF001 - intentional reuse
    if cfg is None:
        return 0
    # Re-check R4: one read for every open row. A failed read is "unknown"
    # (None), never "nothing pending": skipping a row whose read failed let
    # the cycle resubmit all four working SELLs.
    rows = league.get_open_positions(asset_class="etf")
    if rows is None:
        return None
    unresolved = 0
    for pos in rows:
        sym = str(pos.get("symbol") or "").upper()
        if not sym:
            continue
        meta = pos.get("metadata") or {}
        pend = meta.get("pending_order") if isinstance(meta, dict) else None
        if not isinstance(pend, dict) or not pend.get("order_id"):
            continue
        outcome = equities.get_order_outcome(str(pend["order_id"]))
        entry = float(pos.get("entry_price") or 0.0) or None
        _apply_order_outcome(
            run_id, sym, side=str(pend.get("side") or "SELL").upper(),
            order_id=str(pend["order_id"]), outcome=outcome,
            booked_qty=float(pend.get("booked_qty") or 0.0),
            position_qty=float(pos.get("quantity") or 0.0)
                + (float(pend.get("booked_qty") or 0.0)
                   if str(pend.get("side") or "").upper() == "SELL" else 0.0),
            entry_price=entry,
            fallback_price=_fetch_close(sym) if outcome["average_price"] is None else None,
            reason="pending_order_resolved",
            submitted_qty=pend.get("submitted_qty"),
            pre_trade=None, pos_metadata=meta,
        )
        if not outcome["terminal"]:
            unresolved += 1
            why = _is_stuck(_pending_tracking(meta, str(pend["order_id"]), outcome))
            if why:
                _STUCK[0] += 1
                league.log_event(
                    "ORDER_STUCK", symbol=sym,
                    message=(f"{pend.get('side')} {pend['order_id']}: {why}. Not "
                             f"resubmitted; a person must check it at Public."),
                    metadata={"order_id": pend["order_id"], "status": outcome["status"],
                              "since": pend.get("since"),
                              "lookup_failures": pend.get("lookup_failures")},
                    run_id=run_id,
                )
                print(f"[etf]   ORDER_STUCK {sym} {pend['order_id']}: {why}")
    return unresolved


# ── Mark-to-market (added 2026-08-08) ──────────────────────────────────────


def _mark_positions_to_market(run_id: Optional[str]) -> None:
    """Refresh unrealized PnL on every open position.

    WHY: this bot opens a basket on a regime change and then holds it,
    potentially for months. Until now nothing updated those rows between
    open and close, so `bot_positions.pnl_usd` stayed NULL for the entire
    holding period — 79 days and counting on the basket opened 2026-05-21.
    The dashboard consequently rendered notional at ENTRY price and
    presented it as current exposure, and there was no way to answer "is
    this basket up or down" without pricing it by hand.

    Same failure shape as everything else found this month: a surface
    stating something with confidence that nothing had actually computed.

    Fail-soft throughout. A pricing failure on one symbol must never
    interfere with the rebalance decision, so every branch swallows and
    continues — this is reporting, not trading logic.

    Written into metadata rather than the pnl_usd/pnl_pct columns on
    purpose: those columns mean REALIZED pnl everywhere else in the
    schema, and overloading them with unrealized marks would make
    `sum(pnl_usd)` silently wrong across every existing query.
    """
    cfg = league._config()  # noqa: SLF001 - intentional reuse
    if cfg is None:
        return

    open_symbols = league.get_open_symbols(asset_class="etf")
    if not open_symbols:
        return

    marked = 0
    total_pnl = 0.0
    for sym in open_symbols:
        try:
            pos = league._get_open_position(cfg, sym)  # noqa: SLF001
            if not pos:
                continue
            qty = float(pos.get("quantity") or 0)
            entry = float(pos.get("entry_price") or 0)
            if qty <= 0 or entry <= 0:
                continue

            price = _fetch_close(sym)
            if price is None or price <= 0:
                continue

            pnl_usd = (price - entry) * qty
            pnl_pct = (price / entry) - 1.0
            total_pnl += pnl_usd

            league.upsert_position(
                symbol=sym,
                asset_class="etf",
                status="open",
                quantity=qty,
                entry_price=entry,
                amount_usd=float(pos.get("amount_usd") or (entry * qty)),
                is_paper=bool(pos.get("is_paper", True)),
                # MERGE, don't replace. upsert_position PATCHes `metadata`
                # wholesale, so passing a bare dict here would destroy the
                # {"dry_run": true} flag written at open — on the very first
                # mark. Caught in the 2026-08-08 audit of this function.
                metadata={
                    **(pos.get("metadata") or {}),
                    "mark_price":   price,
                    "mark_pnl_usd": round(pnl_usd, 4),
                    "mark_pnl_pct": round(pnl_pct, 6),
                    "marked_at":    _utcnow_iso(),
                },
            )
            marked += 1
            print(f"[etf] mark {sym}: {entry:.2f} -> {price:.2f} "
                  f"({pnl_pct*100:+.2f}%, ${pnl_usd:+.2f})")
        except Exception as e:  # noqa: BLE001 - reporting must never break trading
            print(f"[etf] mark {sym} failed: {e!r}")

    if marked:
        print(f"[etf] basket unrealized: ${total_pnl:+.2f} across {marked} position(s)")
        league.log_event(
            "POSITIONS_MARKED",
            message=f"Marked {marked} position(s); unrealized ${total_pnl:+.2f}.",
            metadata={
                "marked":           marked,
                "symbols":          open_symbols,
                "unrealized_total": round(total_pnl, 4),
            },
            run_id=run_id,
        )


# ── Core ────────────────────────────────────────────────────────────────────


def run_cycle() -> str:
    """Run one full cycle. Returns the final League run status."""
    final_status = "success"
    error_count = 0
    trade_count = 0

    s = bot_state.load_state(default_capital=PAPER_CAPITAL_DEFAULT)
    print(f"[etf] state loaded: last_target={s['last_target_set']!r} "
          f"capital=${s['paper_capital']:.2f}")

    # Read mode FIRST. Defaults to 'paper' on any lookup failure (safe
    # fallback — never accidentally trade real money if registry is unreachable).
    mode = league.get_bot_mode()
    print(f"[etf] mode={mode}")

    run_id = league.start_run("cron")
    print(f"[etf] league run_id={run_id}")
    _take_write_failures()  # count only this cycle's failed ledger writes

    try:
        if s.get("ledger_unavailable"):
            # Review F6, 2026-12-23: never trade on a failed ledger read.
            print("[etf] bot_positions unreadable; no trading this cycle")
            league.log_event(
                "LEDGER_READ_FAILED",
                message="open positions could not be read; cycle stopped before trading",
                run_id=run_id,
            )
            final_status = "failed"
            error_count += 1
            return final_status

        if mode == "live":
            # Resolve orders an earlier cycle left working before deciding
            # anything new (review F2, 2026-12-23).
            _STUCK[0] = 0
            unresolved = _reconcile_pending_orders(run_id)
            wf = _take_write_failures()
            if wf and unresolved is not None:
                # Re-check R1: reconciliation could not record what Public
                # reported; the ledger no longer matches the account.
                error_count += wf
                final_status = "failed"
                print(f"[etf] {wf} ledger write(s) failed during reconciliation; no new orders")
                return final_status
            if unresolved is None:
                league.log_event(
                    "LEDGER_READ_FAILED",
                    message="open positions could not be read for order reconciliation",
                    run_id=run_id,
                )
                final_status = "failed"
                error_count += 1
                return final_status
            if unresolved:
                print(f"[etf] {unresolved} order(s) still pending; no new orders this cycle")
                league.log_event(
                    "ORDERS_PENDING",
                    message=f"{unresolved} order(s) still working; rebalance deferred",
                    run_id=run_id,
                )
                # R5: an order stuck past the limit fails the run (alerts).
                final_status = "failed" if _STUCK[0] else "warning"
                error_count += 1
                return final_status
            # Reconciliation may have closed or filled rows: re-derive the
            # held set from the ledger rather than the pre-reconcile read.
            s = bot_state.load_state(default_capital=PAPER_CAPITAL_DEFAULT)
            if s.get("ledger_unavailable"):
                league.log_event(
                    "LEDGER_READ_FAILED",
                    message="open positions could not be re-read after reconciliation",
                    run_id=run_id,
                )
                final_status = "failed"
                error_count += 1
                return final_status

        spy_bars = get_public_bars("SPY", period=BARS_PERIOD)
        if not spy_bars:
            print("[etf] WARN: could not fetch SPY bars; aborting cycle")
            league.log_event(
                "BARS_FETCH_FAILED",
                symbol="SPY",
                message="Public bars unavailable; skipping rebalance.",
                run_id=run_id,
            )
            final_status = "warning"
            error_count += 1
            return final_status

        plan = strategy.derive_plan(spy_bars)
        target_set = sorted(plan.target_weights.keys())
        print(f"[etf] regime={plan.regime} reason={plan.regime_reason!r}")
        print(f"[etf] target_set={target_set!r}")

        # Always emit a snapshot event so the dashboard has timeline data.
        league.log_event(
            "REGIME_CHECK",
            message=plan.regime_reason,
            metadata={
                "regime": plan.regime,
                "spy_close": plan.spy_close,
                "spy_sma": plan.spy_sma,
                "target": target_set,
            },
            run_id=run_id,
        )

        if plan.regime == "unknown":
            # We don't trade when we can't classify the market.
            print("[etf] regime=unknown; no rebalance")
            final_status = "warning" if final_status != "failed" else final_status
            return final_status

        # Mark open positions to market before deciding whether to rebalance.
        # Runs on EVERY cycle, including the no-op ones — which is the point.
        _mark_positions_to_market(run_id)

        if target_set == s["last_target_set"]:
            print("[etf] target unchanged; no rebalance")
            return final_status

        # ── Rebalance ──
        print(f"[etf] REGIME CHANGE — rebalancing "
              f"{s['last_target_set']!r} -> {target_set!r}")
        league.log_event(
            "REGIME_CHANGE",
            message=f"{s['last_target_set']} -> {target_set}",
            metadata={"regime": plan.regime, "target": target_set},
            run_id=run_id,
        )

        # Step 1: close every previously-held symbol that's no longer in target.
        # We assume the open bot_positions rows from past cycles are still
        # authoritative; we don't read positions from anywhere else.
        prev = set(s["last_target_set"])
        new = set(target_set)
        to_close = sorted(prev - new)
        to_open  = sorted(new - prev)
        # On the first ever cycle prev is empty, so to_open == sorted(new) — the
        # full target set, opened fresh. On a regime change the two baskets in
        # this bot don't overlap (RISK_ON vs RISK_OFF), so to_close is the entire
        # old basket and to_open is the entire new basket.

        # We need each previously-held symbol's open row to compute PnL.
        # The simplest approach: for each to_close symbol, look up the open
        # position via league._get_open_position. We don't import the helper
        # directly — we use close_position which handles "no open row" as
        # a no-op safely.
        errors_before_close = error_count
        for sym in to_close:
            price = _fetch_close(sym)
            if price is None:
                if mode == "live":
                    league.log_event(
                        "PRICE_UNAVAILABLE", symbol=sym,
                        message="cannot fetch latest close; skipping live SELL",
                        run_id=run_id,
                    )
                    error_count += 1
                else:
                    print(f"[etf]   close {sym}: price unavailable; recording exit without PnL")
                    league.close_position(symbol=sym, close_reason="regime_change_no_price")
                    trade_count += 1
                continue
            # We need entry/quantity to compute pnl; pull it via the internal helper.
            read_ok, pos = league.read_open_position(sym)
            if not read_ok:
                # Re-check R4 / F6: an unreadable row is not "no row".
                league.log_event(
                    "LEDGER_READ_FAILED", symbol=sym,
                    message="open row unreadable; exit skipped", run_id=run_id,
                )
                error_count += 1
                continue
            if pos and pos.get("quantity") and pos.get("entry_price"):
                qty = float(pos["quantity"])
                entry_price = float(pos["entry_price"])
                if mode == "live":
                    sell_qty = _live_exit_quantity(run_id, sym, pos, qty, entry_price)
                    if sell_qty is None:
                        error_count += 1
                        continue
                    result = _live_close_position(
                        run_id, sym, sell_qty, entry_price, price,
                        reason="regime_change",
                        recorded_qty=qty,
                        pos_metadata=pos.get("metadata") or {},
                    )
                    wf = _take_write_failures()
                    error_count += wf
                    if result is not None and wf:
                        trade_count += 1  # it traded, but the ledger write failed
                        continue
                    if result is None:
                        # risk refused or order failed — already logged, count as error.
                        error_count += 1
                        continue
                    pnl_usd, pnl_pct = result
                else:
                    pnl_usd, pnl_pct = _close_position(
                        run_id, sym, qty=qty, entry_price=entry_price,
                        exit_price=price, reason="regime_change",
                    )
                print(f"[etf]   close {sym} @ {price:.2f} pnl=${pnl_usd:.2f} ({pnl_pct*100:+.2f}%)")
                trade_count += 1
            else:
                # No prior open row found.
                if mode == "live":
                    # Can't sell what we don't track. Surface the inconsistency.
                    league.log_event(
                        "NO_PRIOR_POSITION", symbol=sym,
                        message="no open bot_position row to SELL against; skipping live exit",
                        run_id=run_id,
                    )
                    error_count += 1
                else:
                    league.log_trade(
                        symbol=sym, side="SELL", asset_class="etf",
                        price=price, reason="regime_change_no_prior_position",
                        strategy="etf_rotation_v1", is_paper=True, run_id=run_id,
                    )
                    print(f"[etf]   close {sym} @ {price:.2f} (no prior open row)")
                    trade_count += 1

        # Step 2: open each new-target symbol with an equal share of capital.
        #
        # ADDED 2026-12-23 (review F3). If any exit failed (risk refusal,
        # order failure, rejection, partial or pending fill, missing ledger
        # row), do NOT open the new basket: the bot would otherwise hold the
        # old and the new basket at once, e.g. buy SGOV while the risk-on
        # basket it meant to sell is still held. The next cycle retries.
        if mode == "live" and error_count > errors_before_close:
            print("[etf] exits incomplete; not opening the new basket this cycle")
            league.log_event(
                "REBALANCE_HALTED",
                message=(f"{error_count - errors_before_close} exit(s) did not "
                         f"complete; new basket {to_open} not opened"),
                metadata={"to_open": to_open}, run_id=run_id,
            )
            to_open = []
        #
        # CAPPED 2026-08-08. Equal-weighting alone made the defensive
        # rotation impossible to execute. RISK_OFF is a SINGLE symbol
        # (SGOV), so per_symbol = paper_capital / 1 = the entire $1000 —
        # against a registry max_order_usd of 250. risk.preflight refused
        # the SGOV BUY every cycle, and would later refuse the SGOV SELL
        # too (max_order_usd applies to closes as well), trapping the bot.
        #
        # The bull basket is 1000/4 = 250.00 exactly and passed only
        # because the check is strictly `>`. Any change to ETF_PAPER_CAPITAL
        # would have broken that leg as well.
        #
        # This is the risk-gate-blocks-the-resolving-action pattern again:
        # the control worked exactly as written, and what it prevented was
        # the bot protecting itself in a downturn. Nothing alerted — the
        # 2026-07-31 regime change was refused four times and retried hourly
        # for three days before anyone noticed.
        _cap = league.get_max_order_usd()
        _equal = s["paper_capital"] / float(len(target_set)) if target_set else 0.0
        per_symbol = min(_equal, float(_cap)) if _cap else _equal
        if _cap and _equal > float(_cap):
            print(f"[etf] sizing capped by registry max_order_usd: "
                  f"${_equal:.2f} -> ${per_symbol:.2f} per symbol "
                  f"({len(target_set)} symbol(s) in target)")
            league.log_event(
                "SIZING_CAPPED",
                message=(f"Equal-weight ${_equal:.2f}/symbol exceeds max_order_usd "
                         f"${float(_cap):.2f}; sized down to ${per_symbol:.2f}. "
                         f"Basket will deploy ${per_symbol * len(target_set):.2f} of "
                         f"${s['paper_capital']:.2f} available."),
                metadata={"equal_weight": _equal, "max_order_usd": float(_cap),
                          "per_symbol": per_symbol, "n_symbols": len(target_set)},
                run_id=run_id,
            )
        for sym in to_open:
            price = _fetch_close(sym)
            if price is None or price <= 0:
                print(f"[etf]   open {sym}: price unavailable; skipping")
                error_count += 1
                continue
            if mode == "live":
                qty = _live_open_position(
                    run_id, sym, per_symbol, price, reason="regime_change",
                )
                wf = _take_write_failures()
                error_count += wf
                if qty is not None and wf:
                    trade_count += 1  # it traded, but the ledger write failed
                    continue
                if qty is None:
                    error_count += 1
                    continue
            else:
                qty = _open_position(
                    run_id, sym, per_symbol, price, reason="regime_change",
                )
            print(f"[etf]   open  {sym} ${per_symbol:.2f} -> {qty:.6f} units @ {price:.2f}")
            trade_count += 1

        # Persist the new target set.
        s["last_target_set"]   = target_set
        s["last_rebalance_at"] = _utcnow_iso()
        # ADDED 2026-12-23 (review F3). A cycle with refused or failed orders
        # is not a success: nothing traded -> failed, some traded -> warning.
        if error_count and final_status == "success":
            final_status = "failed" if trade_count == 0 else "warning"
        return final_status

    except Exception as e:  # noqa: BLE001 - guard the cycle
        traceback.print_exc()
        final_status = "failed"
        error_count += 1
        try:
            cfg = league._config()  # noqa: SLF001
            if cfg is not None:
                # Direct error row — log_event is a softer surface.
                pass
        except Exception:  # noqa: BLE001
            pass
        return final_status

    finally:
        # Always update state and close out the run.
        try:
            bot_state.save_state(s)
        except Exception:  # noqa: BLE001
            pass
        try:
            league.end_run(
                run_id=run_id,
                status=final_status,
                trade_count=trade_count,
                error_count=error_count,
            )
        except Exception:  # noqa: BLE001
            pass


if __name__ == "__main__":
    status = run_cycle()
    print(f"[etf] cycle status={status}")
    # GHA treats non-zero exit as workflow failure; we intentionally exit 0
    # even on internal warnings so the schedule keeps running. failed status
    # is recorded in bot_runs / bot_status for visibility.
    sys.exit(0)
