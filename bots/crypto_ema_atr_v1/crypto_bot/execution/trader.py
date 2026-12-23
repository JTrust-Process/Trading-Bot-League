# crypto_bot/execution/trader.py

import os
import re
import time
import uuid
from datetime import datetime, timezone
from crypto_bot.exchange.public_api import (
    get_primary_account_id,
    place_order_buy,
    place_order_sell,
    get_order,
    get_cash_buying_power,
    get_crypto_position_quantity,
)
from crypto_bot.logging import supabase_logger
from crypto_bot.logging.logger import log, log_error, log_warn
from crypto_bot.notifications import discord
from crypto_bot.state.state import record_win, record_loss, record_exit, candle_index, save_state
from crypto_bot.config.settings import (
    STOP_LOSS_PCT, TAKE_PROFIT_PCT, is_dry_run, get_min_buying_power_buffer,
    get_atr_sl_multiplier, get_atr_tp_multiplier, get_crypto_fee_per_order,
)
from crypto_bot.data.coingecko import compute_atr

FILL_POLL_ATTEMPTS = 8
FILL_POLL_DELAY    = 2.5

_TERMINAL = frozenset({"FILLED", "CANCELLED", "QUEUED_CANCELLED", "REJECTED", "EXPIRED", "REPLACED"})
PENDING_LOOKUP_FAILURES_ESCALATE = int(float(os.getenv("PENDING_LOOKUP_FAILURES_ESCALATE", "3") or 3))
PENDING_ORDER_ESCALATE_HOURS = float(os.getenv("PENDING_ORDER_ESCALATE_HOURS", "72") or 72)


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _num(v) -> float:
    try:
        f = float(str(v))
    except Exception:
        return 0.0
    return f if f == f and f not in (float("inf"),) and f > 0 else 0.0


def _definite_refusal(e: Exception) -> bool:
    """Public answered with a 4xx (other than 408/429): the order was not
    accepted. Anything else (network error, timeout, 5xx) is unknown."""
    m = re.match(r"HTTP (\d{3}) ", str(e))
    return bool(m) and 400 <= int(m.group(1)) < 500 and int(m.group(1)) not in (408, 429)


def _pending_stuck(p: dict) -> str | None:
    if int(p.get("lookups") or 0) >= PENDING_LOOKUP_FAILURES_ESCALATE:
        return f"Public could not find the order on {p['lookups']} consecutive runs"
    try:
        since = datetime.fromisoformat(str(p.get("submitted_at")))
    except (TypeError, ValueError):
        return None
    hours = (datetime.now(timezone.utc) - since).total_seconds() / 3600.0
    if hours >= PENDING_ORDER_ESCALATE_HOURS:
        return f"order still working after {hours:.0f} hours"
    return None



def compute_stop_levels(symbol: str, entry: float, run_id: str | None) -> tuple[float, float, str]:
    """
    Calculate stop loss and take profit levels for a hypothetical entry at
    `entry`. Used by both the engine (BEFORE position sizing — audit C3) and
    by trader.buy() if a pre-computed value isn't supplied.

    Tries ATR-based scaling first (volatility-adaptive). If ATR fetch fails,
    falls back to fixed percentages from settings.

    Returns (stop_loss, take_profit, method_used).  method_used is "ATR" or "FIXED".
    """
    try:
        atr = compute_atr(symbol, period=14)
        if atr is not None and atr > 0:
            sl_mult = get_atr_sl_multiplier()
            tp_mult = get_atr_tp_multiplier()
            sl = entry - (sl_mult * atr)
            tp = entry + (tp_mult * atr)
            sl_pct = ((entry - sl) / entry) * 100
            tp_pct = ((tp - entry) / entry) * 100
            log(
                f"[trader] {symbol} ATR={atr:.2f} → SL={sl:.2f} (-{sl_pct:.2f}%) "
                f"TP={tp:.2f} (+{tp_pct:.2f}%)",
                run_id,
            )
            return round(sl, 6), round(tp, 6), "ATR"
    except Exception as e:
        log_warn(f"[trader] ATR calc failed for {symbol}: {e} — falling back to fixed %", run_id)

    # Fallback: fixed percentages
    sl = round(entry * (1 - STOP_LOSS_PCT), 6)
    tp = round(entry * (1 + TAKE_PROFIT_PCT), 6)
    log(f"[trader] {symbol} using fixed SL={sl:.2f} TP={tp:.2f}", run_id)
    return sl, tp, "FIXED"


# Backwards-compatible alias — kept so any external callers (research scripts,
# notebooks) that imported the old name don't break.
_calculate_sl_tp = compute_stop_levels


def stop_pct_from_levels(entry: float, stop_loss: float) -> float:
    """Helper: return |entry - stop_loss| / entry as a fraction.
    Used by RiskManager.position_size_usd for accurate sizing."""
    if entry <= 0:
        return 0.0
    return max(0.0, (entry - stop_loss) / entry)


class Trader:
    def __init__(self, state: dict, run_id: str | None = None):
        self.state       = state
        self.run_id      = run_id
        self._account_id = None
        self._dry_run    = is_dry_run()
        if self._dry_run:
            log("DRY RUN mode enabled — orders will be simulated, not placed", run_id)

    @property
    def positions(self) -> dict:
        return self.state.setdefault("positions", {})

    def _get_account_id(self) -> str:
        if self._account_id is None:
            self._account_id = get_primary_account_id()
        return self._account_id

    # ── Saving before sending (round 3c P1, round 3d) ─────────────────────────
    def _save_before_send(self) -> str | None:
        """Write the pending order to BOTH copies of state before the POST.
        None when saved; otherwise why not (then nothing may be sent). The
        local file alone is not enough: Fly loses it when the machine
        restarts, and the restarted run reads the Supabase mirror."""
        try:
            mirrored = save_state(self.state)
        except Exception as e:
            return f"state file could not be written ({e})"
        if mirrored is False:
            return "state mirror could not be written"
        return None

    def _log_once(self, order_id, recovered: bool, *args, **kwargs) -> bool:
        """Write the trade row unless a later run finds Public's order id is
        already logged (its state was an older copy). False when the trade
        log could not be read: the caller then books nothing yet."""
        if recovered and order_id and not self._dry_run:
            rec = supabase_logger.trade_recorded(order_id)
            if rec is None:
                return False
            if rec:
                log_warn(f"[trader] order {order_id} already in the trade log; not logged again",
                         self.run_id)
                return True
        supabase_logger.log_trade(*args, order_id=order_id, **kwargs)
        return True

    # ── BUY ────────────────────────────────────────────────────────────────────
    # Round 3d (reviewer N6): a BUY records a position only for what Public
    # reports FILLED for the bot's own order id. The order is saved as
    # pending_buys[symbol] before the POST; a rejected, cancelled or expired
    # order books nothing; a partial books the filled part; a lost answer or
    # a working order is looked up on later runs, never re-bought.
    def has_pending_buy(self, symbol: str) -> bool:
        return bool((self.state.get("pending_buys") or {}).get(symbol))

    def buy(
        self,
        symbol: str,
        price: float,
        usd_amount: float,
        sl_tp: tuple[float, float, str] | None = None,
    ) -> None:
        """
        Audit C3: callers may now pass pre-computed (sl, tp, method) so the
        same ATR result that drove sizing is also used as the stop/target.
        """
        if self.has_pending_buy(symbol) or symbol in self.positions:
            log_warn(f"[trader] BUY {symbol} skipped — an order or position already exists",
                     self.run_id)
            return
        if self._dry_run:
            log(f"[DRY RUN] Would BUY {symbol} ${usd_amount:.2f}", self.run_id)
            self._open_position(symbol, price, usd_amount / price, sl_tp, None,
                                estimated=True, recovered=False)
            return

        try:
            cash_bp = get_cash_buying_power(self._get_account_id())
            buffer  = get_min_buying_power_buffer()
            if cash_bp - usd_amount < buffer:
                log_warn(
                    f"[trader] BUY {symbol} skipped — buying power ${cash_bp:.2f} "
                    f"would drop below ${buffer:.2f} buffer after ${usd_amount:.2f} order",
                    self.run_id,
                )
                return
            log(
                f"[trader] Buying power check passed — ${cash_bp:.2f} available, "
                f"need ${usd_amount:.2f} + ${buffer:.2f} buffer",
                self.run_id,
            )
        except Exception as e:
            # FAIL CLOSED — if we can't verify buying power, don't trade.
            log_error(f"[trader] BUY {symbol} skipped — buying power check failed: {e}", self.run_id)
            discord.notify_error(f"BUY {symbol}", f"Buying power check failed: {e}")
            return

        order_id = str(uuid.uuid4())
        pend = self.state.setdefault("pending_buys", {})
        pend[symbol] = {
            "order_id": order_id, "usd_amount": usd_amount, "quote": price,
            "sl_tp": list(sl_tp) if sl_tp else None,
            "submitted_at": _utcnow_iso(), "lookups": 0,
        }
        why = self._save_before_send()
        if why:
            pend.pop(symbol, None)
            log_error(f"[trader] BUY {symbol} not sent — {why}", self.run_id)
            discord.notify_error(f"BUY {symbol}", f"{why}; not buying")
            return
        try:
            place_order_buy(self._get_account_id(), symbol, usd_amount, client_order_id=order_id)
        except Exception as e:
            if _definite_refusal(e):
                pend.pop(symbol, None)
                log_error(f"[trader] BUY {symbol} refused by Public: {e}", self.run_id)
                discord.notify_error(f"BUY {symbol}", str(e))
                return
            log_warn(f"[trader] BUY {symbol} order {order_id}: answer lost ({e}); "
                     f"looking it up, not resending", self.run_id)
        self.resolve_pending_buy(symbol, price, polls=FILL_POLL_ATTEMPTS, recovered=False)

    def resolve_pending_buy(self, symbol: str, price: float, polls: int = 1,
                            recovered: bool = True) -> None:
        pend = self.state.setdefault("pending_buys", {})
        p = pend.get(symbol)
        if not p:
            return
        order, status = self._lookup(p["order_id"], polls)
        filled = _num((order or {}).get("filledQuantity"))
        if status == "FILLED" and filled <= 0:
            status = "FILLED_NO_QTY"  # never booked as nothing, never guessed
        if status not in _TERMINAL:
            self._still_pending("BUY", symbol, p, status)
            return
        if filled <= 0:
            pend.pop(symbol, None)
            log_warn(f"[trader] BUY {symbol} order {p['order_id']} ended {status}; nothing bought",
                     self.run_id)
            discord.notify_error(f"BUY {symbol}", f"Order ended {status} with no fill.")
            return
        avg = _num((order or {}).get("averagePrice"))
        fill_price = avg if avg > 0 else float(p.get("quote") or price)
        sl_tp = tuple(p["sl_tp"]) if p.get("sl_tp") else None
        if not self._open_position(symbol, fill_price, filled, sl_tp, p["order_id"],
                                   estimated=avg <= 0, recovered=recovered,
                                   usd_amount=float(p.get("usd_amount") or 0)):
            return  # trade log unreadable: stays pending, looked up next run
        pend.pop(symbol, None)

    def _open_position(self, symbol, fill_price, qty, sl_tp, order_id, *,
                       estimated, recovered, usd_amount=None) -> bool:
        if sl_tp is not None:
            sl, tp, method = sl_tp
        else:
            sl, tp, method = compute_stop_levels(symbol, fill_price, self.run_id)
        reason = "DRY_RUN/entry" if self._dry_run else "entry"
        if not self._log_once(order_id, recovered, symbol, "BUY", fill_price, qty, 0.0,
                              reason, self.run_id):
            log_warn(f"[trader] BUY {symbol} order {order_id}: trade log unreadable; "
                     f"kept pending", self.run_id)
            return False
        # Monotonic index, NOT len(price_history) — see state.candle_index().
        candles_at_entry = candle_index(self.state, symbol)
        self.positions[symbol] = {
            "entry":            fill_price,
            "usd_amount":       qty * fill_price,
            "size_estimate":    qty,
            "stop_loss":        sl,
            "take_profit":      tp,
            "candles_at_entry": candles_at_entry,
            "entry_candle":     candles_at_entry,  # legacy compat
            "exit_method":      method,            # "ATR" or "FIXED" — for analysis
        }
        if self._dry_run:
            self.positions[symbol]["dry_run"] = True
        else:
            # The only proof a live sell accepts (round 3d): Public's FILLED
            # quantity for the bot's own order id.
            self.positions[symbol]["buy_order_id"] = order_id
            self.positions[symbol]["filled_qty"] = qty
            if estimated:
                self.positions[symbol]["entry_estimated"] = True
        mode = "DRY RUN " if self._dry_run else ""
        log(
            f"{mode}BUY  {symbol} | fill={fill_price:.2f} | amount=${qty * fill_price:.2f} | "
            f"qty={qty:.8f} | SL={sl:.2f} TP={tp:.2f} ({method})"
            f"{' | asked $%.2f' % usd_amount if usd_amount else ''}",
            self.run_id,
        )
        if not self._dry_run:
            discord.notify_buy(symbol, fill_price, qty * fill_price, sl, tp)
        return True

    def _lookup(self, order_id: str, polls: int):
        order = None
        status = ""
        for attempt in range(max(1, polls)):
            try:
                order = get_order(self._get_account_id(), order_id)
            except Exception as e:
                order = None
                log_warn(f"[trader] order {order_id} lookup failed: {e}", self.run_id)
            status = str((order or {}).get("status") or "").upper()
            if status in _TERMINAL:
                break
            if attempt < polls - 1:
                time.sleep(FILL_POLL_DELAY)
        return order, status

    def _still_pending(self, side: str, symbol: str, p: dict, status: str) -> None:
        p["lookups"] = 0 if status else int(p.get("lookups") or 0) + 1
        why = _pending_stuck(p)
        msg = (f"{side} {symbol} order {p['order_id']} status={status or 'NOT FOUND'}; "
               f"waiting, not resent")
        if why:
            log_error(f"[trader] {msg}: {why}. A person must check it at Public.", self.run_id)
            discord.notify_error(f"{side} {symbol} STUCK", f"{msg}: {why}.")
        else:
            log_warn(f"[trader] {msg}", self.run_id)

    # ── SELL ───────────────────────────────────────────────────────────────────
    # Round 3 (2026-12-23): sell only the bot's recorded quantity, never the
    # owner's crypto in the same account.
    # Round 3b (reviewer N2): an order whose outcome is unknown (lost answer,
    # still working after polling) is recorded in pending_sell BEFORE the POST
    # and is never resent; every run looks it up instead. Only Public's order
    # status books a sale. After PENDING_LOOKUP_FAILURES_ESCALATE runs without
    # Public finding it, or PENDING_ORDER_ESCALATE_HOURS, a person is alerted.
    def has_pending_sell(self, symbol: str) -> bool:
        return bool((self.positions.get(symbol) or {}).get("pending_sell"))

    def sell(self, symbol: str, price: float, reason: str = "signal") -> None:
        if symbol not in self.positions:
            log_error(f"[trader] sell called for {symbol} but no open position", self.run_id)
            return

        pos = self.positions[symbol]
        if pos.get("pending_sell"):
            self.resolve_pending_sell(symbol, price)
            return
        entry_price   = pos["entry"]
        usd_amount    = pos["usd_amount"]
        size_estimate = pos.get("size_estimate", 0)

        if not self._dry_run:
            # Round 3d: the one ownership check every live sell passes. A
            # quantity is the bot's only when Public reported it FILLED for
            # the bot's own BUY order; anything else may be the owner's.
            why = self._not_bot_owned(pos)
            if why:
                msg = f"{why}; not selling. A person must check it against Public."
                log_error(f"[trader] SELL {symbol} refused — {msg}", self.run_id)
                discord.notify_error(f"SELL {symbol}", msg)
                return

        if (not size_estimate or size_estimate <= 0) and not self._dry_run:
            size_estimate = _num(pos.get("filled_qty"))  # never dollars / price
            pos["size_estimate"] = size_estimate
        if not size_estimate or size_estimate <= 0:
            size_estimate = usd_amount / entry_price
            log_warn(
                f"[trader] {symbol} size_estimate was 0 — recalculated as {size_estimate:.8f} from entry",
                self.run_id,
            )
            pos["size_estimate"] = size_estimate

        if self._dry_run:
            log(f"[DRY RUN] Would SELL {symbol} qty={size_estimate:.8f}", self.run_id)
            self._book_sell(symbol, price, size_estimate, None, reason, 0.0)
            return

        recorded_qty = size_estimate
        try:
            real_qty = get_crypto_position_quantity(self._get_account_id(), symbol)
        except Exception as e:
            real_qty = None
            log_warn(f"[trader] Portfolio quantity check failed: {e}", self.run_id)
        if real_qty is None or real_qty <= 0:
            msg = (f"Could not confirm the account holds {symbol}; not selling. "
                   f"Bot record: {recorded_qty:.8f}. A person should check Public.")
            log_error(f"[trader] SELL {symbol} refused — {msg}", self.run_id)
            discord.notify_error(f"SELL {symbol}", msg)
            return
        qty = min(recorded_qty, real_qty)
        if real_qty > recorded_qty * 1.0001:
            log_warn(
                f"[trader] {symbol} account holds {real_qty:.8f}, bot record "
                f"{recorded_qty:.8f} — selling only the bot's {qty:.8f}",
                self.run_id,
            )

        order_id = str(uuid.uuid4())
        pos["pending_sell"] = {
            "order_id": order_id, "qty": qty, "held_at_submit": real_qty,
            "reason": reason, "submitted_at": _utcnow_iso(), "lookups": 0,
        }
        # Round 3c (reviewer P1): the pending order is saved BEFORE the POST,
        # so a process that dies mid-sale cannot send it again on the next
        # run. If the local state file cannot be written, nothing is sent.
        why = self._save_before_send()
        if why:
            pos.pop("pending_sell", None)
            msg = f"could not save the order record before sending ({why}); not selling"
            log_error(f"[trader] SELL {symbol} refused — {msg}", self.run_id)
            discord.notify_error(f"SELL {symbol}", msg)
            return
        try:
            place_order_sell(self._get_account_id(), symbol, qty, client_order_id=order_id)
        except Exception as e:
            if _definite_refusal(e):
                pos.pop("pending_sell", None)
                log_error(f"[trader] SELL {symbol} refused by Public: {e}", self.run_id)
                discord.notify_error(f"SELL {symbol}", str(e))
                return
            log_warn(
                f"[trader] SELL {symbol} order {order_id}: answer lost ({e}); "
                f"looking it up, not resending",
                self.run_id,
            )
        self.resolve_pending_sell(symbol, price, polls=FILL_POLL_ATTEMPTS, recovered=False)

    @staticmethod
    def _not_bot_owned(pos: dict) -> str | None:
        if pos.get("dry_run"):
            return "the position was opened by a dry run (no real order bought it)"
        if not pos.get("buy_order_id") or _num(pos.get("filled_qty")) <= 0:
            return ("the position has no confirmed fill of the bot's own BUY order "
                    "(recorded before round 3d, or restored by hand)")
        return None

    def resolve_pending_sell(self, symbol: str, price: float, polls: int = 1,
                             recovered: bool = True) -> None:
        pos = self.positions.get(symbol) or {}
        p = pos.get("pending_sell")
        if not p:
            return
        order, status = self._lookup(p["order_id"], polls)
        if status not in _TERMINAL:
            self._still_pending("SELL", symbol, p, status)
            return
        filled = _num((order or {}).get("filledQuantity"))
        if filled > 0 and recovered and not self._dry_run:
            rec = supabase_logger.trade_recorded(p["order_id"])
            if rec is None:
                log_warn(f"[trader] SELL {symbol} order {p['order_id']}: trade log "
                         f"unreadable; kept pending", self.run_id)
                return
            p["already_logged"] = bool(rec)
        pos.pop("pending_sell", None)
        if status == "FILLED" and filled <= 0:
            filled = float(p.get("qty") or 0)
        if filled <= 0:
            log_warn(f"[trader] SELL {symbol} order {p['order_id']} ended {status}; nothing sold",
                     self.run_id)
            discord.notify_error(f"SELL {symbol}", f"Order ended {status} with no fill.")
            return
        avg = _num((order or {}).get("averagePrice"))
        fill_price = avg if avg > 0 else price
        recorded = float(pos.get("size_estimate") or 0)
        sold = min(filled, recorded)
        residual = recorded - sold
        held = float(p.get("held_at_submit") or 0)
        if residual <= max(1e-8, recorded * 1e-6) or (held > 0 and filled >= held * (1 - 1e-6)):
            residual = 0.0  # nothing left, or the record was an estimate a touch high
        self._book_sell(symbol, fill_price, sold, p["order_id"], p.get("reason") or "exit", residual,
                        already_logged=bool(p.get("already_logged")))

    def _book_sell(self, symbol: str, fill_price: float, sold: float, order_id,
                   reason: str, residual: float, already_logged: bool = False) -> None:
        pos = self.positions[symbol]
        entry_price = pos["entry"]
        partial_fill = residual > 0
        # P&L from actual quantities, then subtract round-trip fees.
        # Public charges per-order (BUY + SELL = 2 × fee). DRY_RUN trades
        # incur no real fees so we leave gross P&L alone in that mode.
        gross_pnl = (fill_price - entry_price) * sold
        if self._dry_run:
            fees = 0.0
            pnl  = gross_pnl
        else:
            fees = get_crypto_fee_per_order() * 2  # round trip
            pnl  = gross_pnl - fees

        mode = "DRY RUN " if self._dry_run else ""
        log(
            f"{mode}SELL {symbol} | fill={fill_price:.2f} | qty={sold:.8f} | "
            f"gross={gross_pnl:+.4f} fees=${fees:.2f} net={pnl:+.4f} | reason={reason}"
            f"{' (PARTIAL)' if partial_fill else ''}",
            self.run_id,
        )
        full_reason = f"DRY_RUN/{reason}" if self._dry_run else reason
        if partial_fill:
            full_reason = f"{full_reason}/partial"
        if already_logged:
            log_warn(f"[trader] order {order_id} already in the trade log; not logged again",
                     self.run_id)
        else:
            supabase_logger.log_trade(symbol, "SELL", fill_price, sold, pnl, full_reason,
                                      self.run_id, order_id=order_id)

        # Capital reflects only realised PnL (regardless of partial vs full).
        self.state["capital"] = self.state.get("capital", 0.0) + pnl

        if partial_fill:
            # Keep the position with the bot's remaining size so a later exit
            # can close it; no win/loss, exit or notification yet.
            pos["size_estimate"] = residual
            if pos.get("filled_qty") is not None:
                pos["filled_qty"] = residual
            pos["usd_amount"]    = residual * entry_price
            return

        if pnl >= 0:
            record_win(self.state, symbol)
        else:
            record_loss(self.state, symbol)
        record_exit(self.state, symbol)
        if not self._dry_run:
            discord.notify_sell(symbol, fill_price, pnl, reason)
        del self.positions[symbol]

    def check_exit(self, symbol: str, price: float) -> str | None:
        pos = self.positions.get(symbol)
        if not pos:
            return None
        if price <= pos.get("stop_loss", float("-inf")):
            return "STOP_LOSS"
        if price >= pos.get("take_profit", float("inf")):
            return "TAKE_PROFIT"
        return None