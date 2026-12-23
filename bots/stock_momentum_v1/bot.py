import os
import time
import uuid
import csv
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, date
from typing import Optional, Dict, Any, List, Tuple, cast

import requests
from dotenv import load_dotenv
from zoneinfo import ZoneInfo
from market_data import get_daily_bars
from strategy import calculate_atr, trend_strength
from momentum import rank_symbols, should_sell_momentum
from breakout import check_breakout
from supabase import create_client
from monitor import monitor
import league_status  # ADDITIVE — fail-silent League heartbeat. Touches NO trading logic.
# ADDITIVE — Phase 1 missed-opportunity observer. Read-only analytics.
# Returns None, never raises, no-op unless MISSED_OPP_TRACKING is enabled.
# Imported defensively so a missing/broken module cannot stop the bot.
try:
    from missed_opps_hook import record_skipped_candidate
except BaseException as _mo_err:  # noqa: BLE001
    print(f"[bot] missed-opportunity tracking unavailable (ignored): {_mo_err!r}")

    def record_skipped_candidate(*_a, **_kw) -> None:  # type: ignore[misc]
        return None
from notify import (
    notify_buy, notify_sell, notify_run_start,
    notify_run_end, notify_error, notify_regime_change,
    notify_daily_summary, notify_stale_bot,
)


# -----------------------------
# Constants / Config
# -----------------------------
AUTH_URL = "https://api.public.com/userapiauthservice/personal/access-tokens"
ACCOUNT_URL = "https://api.public.com/userapigateway/trading/account"
QUOTES_URL_TMPL = "https://api.public.com/userapigateway/marketdata/{accountId}/quotes"
ORDER_URL_TMPL = "https://api.public.com/userapigateway/trading/{accountId}/order"
PORTFOLIO_V2_URL_TMPL = "https://api.public.com/userapigateway/trading/{accountId}/portfolio/v2"
PREFLIGHT_URL_TMPL = "https://api.public.com/userapigateway/trading/{accountId}/preflight/single-leg"


class PreTradeBlocked(Exception):
    """Raised when a pre-trade safety check declines a BUY order.

    Deliberately an Exception subclass so the existing `except Exception`
    handler at the BUY call site skips the symbol cleanly. That matters:
    if a declined order returned normally instead, the caller would go on
    to increment trade counters, write entry state, call log_trade(), and
    upsert_open_position() — manufacturing a phantom position for an order
    that was never placed.

    Only BUYs raise this. SELLs are NEVER blocked — see
    place_market_sell_quantity for why.
    """

NY_TZ = ZoneInfo("America/New_York")

# Public rejects equity quantities with more than 5 decimals (HTTP 400,
# observed 2026-12-22 20:17Z on live sells). Round DOWN so an
# exit never asks for more shares than are held. Fixed 2026-12-22.
EQUITY_QTY_DECIMALS = 5


def format_equity_quantity(quantity: float) -> Optional[str]:
    """`quantity` rounded DOWN to 5 decimals as a string; None if that is not > 0."""
    from decimal import Decimal, InvalidOperation, ROUND_DOWN
    try:
        q = Decimal(str(float(quantity)))
    except (TypeError, ValueError, InvalidOperation):
        return None
    if not q.is_finite():
        return None
    q = q.quantize(Decimal(1).scaleb(-EQUITY_QTY_DECIMALS), rounding=ROUND_DOWN)
    if q <= 0:
        return None
    return f"{q:.{EQUITY_QTY_DECIMALS}f}"

# FIXED 2026-12-22. Was the bare relative name "state.json", shared with
# crypto_ema_atr_v1 (same process, cwd /app on Fly), so the two bots
# overwrote each other's file. Anchored next to this bot instead.
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json")
STOP_FILE = "STOP.txt"

# Supabase client — initialized after load_dotenv() in main()
supabase = None
_last_regime: str | None = None  # track regime changes for notifications

# Preflight estimates handoff (added 2026-07-25).
#
# pre_trade_check_buy() computes cost / fee / buying-power estimates from
# Public's preflight response. log_trade() mirrors trades into the League's
# bot_trades table, which HAS a jsonb metadata column — so we stash the
# estimates here keyed by symbol and attach them at log time.
#
# Why a module-level handoff rather than a parameter: log_trade() is called
# from ~8 sites across the exit paths and threading a new argument through
# all of them is churn with more risk than value. Entries are POPPED on read
# so a stale estimate can never attach to a later trade.
#
# Note the bot's OWN `trades` table has a fixed schema with no jsonb column;
# these estimates therefore land only in the League mirror. Adding them to
# the bot's own project would need a migration.
_LAST_PREFLIGHT: Dict[str, Any] = {}

def _load_last_regime_from_supabase() -> Optional[str]:
    """Load last known regime from Supabase to avoid UNKNOWN → X spam on GHA restarts."""
    global supabase
    if supabase is None:
        return None
    try:
        res = supabase.table("bot_logs").select("details").eq("event", "MARKET_REGIME").order(
            "timestamp_utc", desc=True
        ).limit(1).execute()
        if res.data:
            row: Dict[str, Any] = cast(Dict[str, Any], res.data[0])
            val = str(row.get("details") or "").strip()
            return val if val in ("bull", "bear") else None
    except Exception:
        pass
    return None


# -----------------------------
# Time helpers
# -----------------------------
def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def today_key_et() -> str:
    return datetime.now(NY_TZ).strftime("%Y-%m-%d")


def today_date_et() -> date:
    return datetime.now(NY_TZ).date()


def ensure_dir(path: str) -> None:
    os.makedirs(path, exist_ok=True)


def is_market_hours_now() -> bool:
    now = datetime.now(NY_TZ)
    if now.weekday() >= 5:
        return False
    open_time = now.replace(hour=9, minute=30, second=0, microsecond=0)
    close_time = now.replace(hour=16, minute=0, second=0, microsecond=0)
    return open_time <= now < close_time


def seconds_until_next_open() -> int:
    now = datetime.now(NY_TZ)
    while now.weekday() >= 5:
        now = now + timedelta(days=1)
        now = now.replace(hour=0, minute=0, second=0, microsecond=0)
    open_time = now.replace(hour=9, minute=30, second=0, microsecond=0)
    if now < open_time:
        return max(0, int((open_time - now).total_seconds()))
    close_time = now.replace(hour=16, minute=0, second=0, microsecond=0)
    if now >= close_time:
        nxt = now + timedelta(days=1)
        while nxt.weekday() >= 5:
            nxt = nxt + timedelta(days=1)
        nxt_open = nxt.replace(hour=9, minute=30, second=0, microsecond=0)
        return max(0, int((nxt_open - now).total_seconds()))
    return 0


# -----------------------------
# Env parsing
# -----------------------------
def get_env_str(name: str, default: str) -> str:
    raw = os.getenv(name)
    if raw is None:
        return default
    raw = raw.strip()
    return raw if raw else default


def get_env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None:
        return default
    raw = raw.strip()
    if not raw:
        return default
    try:
        return int(raw)
    except Exception:
        return default


def get_env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None:
        return default
    raw = raw.strip()
    if not raw:
        return default
    try:
        return float(raw)
    except Exception:
        return default


def get_env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    raw = raw.strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "y", "on")


# -----------------------------
# Safe formatting helpers (LOGGING ONLY)
# -----------------------------
#
# ADDED 2026-09-11 after a real incident. These exist because an f-string in
# a LOG line took down a trading cycle.
#
# WHAT HAPPENED
#   The 2026-08-08 ATR restructure made `fee_adjusted_tp` legitimately None
#   when take-profit scaling is unavailable (no bars, or ATR below
#   ATR_VOL_THRESHOLD). The TP_SL_HOLD log at the bottom of the exit loop
#   still formatted it with `{fee_adjusted_tp:.2%}`, which raises:
#
#       TypeError: unsupported format string passed to NoneType.__format__
#
#   That exception was raised INSIDE the per-symbol exit loop, which has no
#   local handler, so it unwound all the way to main()'s `except Exception`.
#   Every remaining symbol's stop-loss went unchecked, the entire entry loop
#   was skipped, and save_state() never ran — because of a log line.
#
# THE RULE THIS ENCODES
#   A logging statement must never be able to raise. Diagnostics exist to
#   observe trading; they must not be able to interrupt it. Use these
#   helpers for ANY value in a log/Discord/details string that could be
#   None — which, after a `x = None` initialisation, is most of them.
#
#   These are for OUTPUT ONLY. Never use them to produce a value that feeds
#   a comparison, a threshold, or an order. A stop-loss must compare real
#   floats and fail loudly if one is missing; it must not silently compare
#   against the string "N/A".


def fmt_pct(value: Any, places: int = 2, na: str = "N/A") -> str:
    """Format a DECIMAL ratio as a percentage. None-safe. Never raises.

    fmt_pct(0.0342) -> '3.42%'   fmt_pct(None) -> 'N/A'
    """
    try:
        if value is None:
            return na
        f = float(value)
        if f != f:  # NaN
            return na
        return f"{f:.{places}%}"
    except (TypeError, ValueError):
        return na


def fmt_money(value: Any, places: int = 2, na: str = "N/A") -> str:
    """Format a USD amount. None-safe. Never raises.

    fmt_money(12.5) -> '12.50'   fmt_money(None) -> 'N/A'
    """
    try:
        if value is None:
            return na
        f = float(value)
        if f != f:
            return na
        return f"{f:.{places}f}"
    except (TypeError, ValueError):
        return na


def fmt_float(value: Any, places: int = 4, na: str = "N/A") -> str:
    """Format a plain float. None-safe. Never raises."""
    try:
        if value is None:
            return na
        f = float(value)
        if f != f:
            return na
        return f"{f:.{places}f}"
    except (TypeError, ValueError):
        return na


def parse_symbols_env(key: str = "SYMBOLS", default: str = "SPY") -> List[str]:
    raw = get_env_str(key, default)
    if not raw:
        return []
    syms = [s.strip().upper() for s in raw.split(",") if s.strip()]
    out: List[str] = []
    seen: set[str] = set()
    for s in syms:
        if s not in seen:
            out.append(s)
            seen.add(s)
    return out


# -----------------------------
# Logging (CSV)
# -----------------------------
def ensure_log_header(path: str) -> None:
    if os.path.exists(path):
        return
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow([
            "timestamp_utc", "event", "symbol", "side",
            "amount_usd", "order_id", "status", "details",
        ])


def append_log(
    log_file: str,
    event: str,
    *,
    symbol: str = "",
    side: str = "",
    amount_usd: str = "",
    order_id: str = "",
    status: str = "",
    details: str = "",
) -> None:
    ensure_log_header(log_file)
    ts = utcnow().isoformat()
    with open(log_file, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow([ts, event, symbol, side, amount_usd, order_id, status, details])
    _log_to_supabase(ts, event, symbol=symbol, side=side, amount_usd=amount_usd,
                     order_id=order_id, status=status, details=details)


def _log_to_supabase(
    ts: str,
    event: str,
    *,
    symbol: str = "",
    side: str = "",
    amount_usd: str = "",
    order_id: str = "",
    status: str = "",
    details: str = "",
) -> None:
    """Write a log entry to Supabase bot_logs. Never crashes the bot."""
    global supabase
    if supabase is None:
        return
    try:
        supabase.table("bot_logs").insert({
            "timestamp_utc": ts,
            "event": event,
            "symbol": symbol or None,
            "side": side or None,
            "amount_usd": amount_usd or None,
            "order_id": order_id or None,
            "status": status or None,
            "details": details or None,
        }).execute()
    except Exception as e:
        print_status("SUPABASE_LOG_ERROR", str(e))


def count_buys_today(log_file: str) -> int:
    """Count ENTRIES only for today (ET).

    MAX_TRADES_PER_DAY exists to limit churn and overtrading, which is a
    property of how often we OPEN positions. Counting exits against it
    meant a day with several stop-losses could exhaust the budget and
    leave the remaining book unmanaged — see run_live_cycle.
    """
    return count_trades_today(log_file, events=["LIVE_BUY_SUBMITTED"])


def print_status(event: str, details: str = "") -> None:
    msg = f"[BOT] {event}"
    if details:
        msg += f" | {details}"
    print(msg, flush=True)


def count_trades_today(log_file: str, events: Optional[List[str]] = None) -> int:
    """
    Count order-submission events for today (ET).

    `events` defaults to BUY + SELL. Pass ["LIVE_BUY_SUBMITTED"] to count
    entries only — see count_buys_today and the note on MAX_TRADES_PER_DAY
    in run_live_cycle for why that distinction matters.

    Prefers Supabase (the only source that persists across ephemeral GHA runs).
    Falls back to the local CSV if Supabase isn't configured — useful for local dev.
    """
    global supabase

    if events is None:
        events = ["LIVE_BUY_SUBMITTED", "LIVE_SELL_SUBMITTED"]

    # Prefer Supabase: persists across GHA runs, which the local CSV does not.
    if supabase is not None:
        try:
            now_et = datetime.now(NY_TZ)
            day_start_et = now_et.replace(hour=0, minute=0, second=0, microsecond=0)
            day_start_utc_iso = day_start_et.astimezone(timezone.utc).isoformat()
            # NOTE: supabase-py expects a `CountMethod` enum for `count`; "exact"
            # is the runtime-accepted string. Suppressing the type warning here
            # is safer than importing from a private postgrest path that varies
            # by client version.
            res = (
                supabase.table("bot_logs")
                .select("event", count="exact")  # type: ignore[arg-type]
                .in_("event", events)
                .gte("timestamp_utc", day_start_utc_iso)
                .execute()
            )
            # supabase-py returns the row count in res.count when count="exact"
            res_count = getattr(res, "count", None)
            if res_count is not None:
                return int(res_count or 0)
            # Fallback: len(data) (capped by default page size, but accurate for low-volume)
            return len(res.data or [])
        except Exception as e:
            print_status("TRADES_COUNT_SUPABASE_ERROR", str(e))
            # Fall through to CSV fallback so the bot still has *some* signal

    # Local CSV fallback (development / Supabase outage)
    if not os.path.exists(log_file):
        return 0  # noqa: RET504
    tkey_et = today_key_et()
    n = 0
    with open(log_file, "r", newline="", encoding="utf-8") as f:
        r = csv.DictReader(f)
        for row in r:
            ev = (row.get("event", "") or "").strip()
            if ev not in events:
                continue
            ts = (row.get("timestamp_utc", "") or "").strip()
            if not ts:
                continue
            try:
                ts_norm = ts.replace("Z", "+00:00")
                dt_utc = datetime.fromisoformat(ts_norm)
                if dt_utc.tzinfo is None:
                    dt_utc = dt_utc.replace(tzinfo=timezone.utc)
                dt_et = dt_utc.astimezone(NY_TZ)
                if dt_et.strftime("%Y-%m-%d") == tkey_et:
                    n += 1
            except Exception:
                if ts.startswith(tkey_et):
                    n += 1
    return n


# -----------------------------
# Supabase logging
# -----------------------------
def log_trade(
    symbol: str,
    side: str,
    entry_price: Optional[float],
    exit_price: Optional[float],
    pnl_pct: Optional[float],
    pnl_usd: Optional[float],
    amount_usd: Optional[float] = None,
    strategy: str = "default",
    order_id: Optional[str] = None,
) -> None:
    """Write a trade event to Supabase. Never crashes the bot.

    order_id (round 3d, reviewer P3) is Public's order id, passed on the
    FIRST booking of an order only. It goes to the League's bot_trades row,
    which is how a recovered order is recognised as already booked."""
    global supabase
    if supabase is None:
        print_status("SUPABASE_SKIP", "client not initialized")
        return
    try:
        record: Dict[str, Any] = {
            "symbol": symbol,
            "side": side,
            "entry_price": entry_price,
            "exit_price": exit_price,
            "pnl_percent": round(pnl_pct * 100, 4) if pnl_pct is not None else None,
            "pnl_usd": pnl_usd,
            "amount_usd": amount_usd,
            "strategy": strategy,
            "timestamp_utc": utcnow().isoformat(),
        }
        supabase.table("trades").insert(record).execute()
    except Exception as e:
        print_status("SUPABASE_ERROR", str(e))

    # League mirror — additive, fail-silent. Stock bot trades use a single
    # log_trade() callsite for both BUY (entry_price set, exit_price/PnL None)
    # and SELL (exit_price + PnL set). We pick the realized price accordingly
    # so bot_trades.price always reflects the side's fill price.
    try:
        is_buy = (side or "").upper() == "BUY"
        # Attach preflight estimates when we have them for this symbol.
        # POP so a stale estimate can never bind to a later trade.
        pre_trade = _LAST_PREFLIGHT.pop((symbol or "").upper(), None)
        league_status.log_trade(
            symbol=symbol,
            side=side,
            price=(entry_price if is_buy else exit_price),
            amount_usd=amount_usd,
            pnl_usd=(None if is_buy else pnl_usd),
            pnl_pct=(None if is_buy else pnl_pct),
            strategy=strategy,
            is_paper=False,  # this code path only runs in live mode (asserted in main())
            order_id=order_id or None,
            metadata=({"pre_trade": pre_trade} if pre_trade else None),
        )
    except Exception:
        pass



# -----------------------------
# Supabase positions tracking
# -----------------------------
def upsert_open_position(
    symbol: str,
    entry_price: float,
    entry_date: str,
    quantity: float,
    amount_usd: float,
    strategy: str,
    estimated: bool = False,
) -> None:
    """Insert or update an open position in Supabase. Never crashes the bot."""
    global supabase
    if supabase is None:
        return
    try:
        # Mark any existing open position as replaced
        supabase.table("positions").update({
            "status": "replaced",
            "updated_at": utcnow().isoformat(),
        }).eq("symbol", symbol).eq("status", "open").execute()
        # Insert fresh record — no unique constraint needed
        supabase.table("positions").insert({
            "symbol": symbol,
            "entry_price": entry_price,
            "entry_date": entry_date,
            "quantity": quantity,
            "amount_usd": amount_usd,
            "strategy": strategy,
            "status": "open",
            "entry_estimated": estimated,
            "updated_at": utcnow().isoformat(),
        }).execute()
    except Exception as e:
        print_status("POSITIONS_ERROR", f"upsert failed for {symbol}: {e}")


def get_open_position(symbol: str) -> Optional[Dict[str, Any]]:
    """Fetch open position record from Supabase. Returns None if not found."""
    global supabase
    if supabase is None:
        return None
    try:
        result = supabase.table("positions").select("*").eq("symbol", symbol).eq("status", "open").execute()
        if result.data and len(result.data) > 0:
            return cast(Dict[str, Any], result.data[0])
        return None
    except Exception as e:
        print_status("POSITIONS_ERROR", f"get failed for {symbol}: {e}")
        return None


def read_open_position_row(symbol: str) -> Tuple[bool, Optional[Dict[str, Any]]]:
    """(read_ok, row). Unlike get_open_position, a failed read is told apart
    from "no open row": (False, None) means the bot cannot know what it owns."""
    global supabase
    if supabase is None:
        return False, None
    try:
        result = supabase.table("positions").select("*").eq("symbol", symbol).eq("status", "open").execute()
        rows = result.data or []
        return True, (cast(Dict[str, Any], rows[0]) if rows else None)
    except Exception as e:
        print_status("POSITIONS_ERROR", f"read failed for {symbol}: {e}")
        return False, None


# Round 3 (2026-12-23): the bot sells only what its own records say it bought.
# Public reports one holding per symbol for the whole account, including any
# shares the owner bought by hand. Selling the broker's quantity sold those
# too.
#
# Round 3b (reviewer N1): ONE source: the open row in the positions ledger.
# Its quantity is set on a fill, lowered on a partial sale, and gone when
# the row closes. Saved state never revives it (round 3 also trusted a
# state copy, which outlived the closed row and sold the owner's shares).
# When a ledger write that should lower or close the record fails, the
# symbol is blocked (state "ledger_blocked") and the bot sells none of it
# until a person checks the row against Public and clears the flag.
_LEDGER_BLOCKED: Dict[str, str] = {}


def _block_symbol(symbol: str, why: str) -> None:
    _LEDGER_BLOCKED[symbol] = f"{utcnow().isoformat()} {why}"
    print_status("LEDGER_BLOCKED", f"{symbol}: {why}")
    try:
        monitor.log_error("ledger_blocked", RuntimeError(f"{symbol}: {why}"), symbol=symbol,
                          severity="critical")
    except Exception:
        pass


def bot_owned_quantity(symbol: str, sstate: Dict[str, Any]) -> Tuple[str, float]:
    """("ok", qty) from the open ledger row; ("none", 0) when there is no
    open row (the bot owns nothing, whatever saved state says);
    ("unreadable", 0) when the ledger cannot be read or the symbol is
    blocked after a failed ledger write."""
    if sstate.get("ledger_blocked") or symbol in _LEDGER_BLOCKED:
        return "unreadable", 0.0
    ok, row = read_open_position_row(symbol)
    if not ok:
        return "unreadable", 0.0
    q = _pos_finite(row.get("quantity")) if row else 0.0
    if q <= 0:
        return "none", 0.0
    if str(row.get("strategy") or "").startswith("dry_run:") and not get_env_bool("DRY_RUN", False):
        # Round 3d: a dry-run row records no real purchase.
        print_status("DRY_RUN_ROW_IGNORED", f"{symbol}: open row was written by a dry run")
        return "none", 0.0
    return "ok", q


def rescale_baselines(sstate: Dict[str, Any], qty: float, account_qty: float) -> None:
    """Round 3b (reviewer N3). peak_value and day_start_value are dollar
    figures for a quantity. When the managed quantity changes without a
    price move (a partial sale, or the first run after round 3 narrowed a
    mixed holding to the bot's part), scale them to the new quantity, so a
    smaller position is not read as a drawdown or a daily loss.
    baseline_qty records the quantity they were measured on; without it
    (state from before round 3b) they were for the whole account holding."""
    bq = _pos_finite(sstate.get("baseline_qty"))
    if abs(bq - qty) <= 1e-9:
        return
    base = bq if bq > 0 else (account_qty or qty)
    f = qty / base if base > 0 else 1.0
    for k in ("peak_value", "day_start_value"):
        if _pos_finite(sstate.get(k)) > 0:
            sstate[k] = float(sstate[k]) * f
    sstate["baseline_qty"] = qty


def reduce_recorded_quantity(symbol: str, sstate: Dict[str, Any], sold: float) -> None:
    """A SELL filled `sold` shares but the position stays open: lower the
    ledger row so the next exit cannot sell the owner's shares instead."""
    if sold <= 0:
        return
    ok, row = read_open_position_row(symbol)
    if not ok:
        _block_symbol(symbol, f"sold {sold} but the ledger could not be read to lower it")
        return
    if not row:
        return
    left = max(0.0, round(_pos_finite(row.get("quantity")) - sold, 8))
    try:
        supabase.table("positions").update({
            "quantity": left, "updated_at": utcnow().isoformat(),
        }).eq("symbol", symbol).eq("status", "open").execute()
    except Exception as e:
        _block_symbol(symbol, f"sold {sold} but lowering the ledger quantity failed: {e}")


def _notify_sell_safe(*args: Any) -> None:
    """Round 3c (reviewer P2): the ledger row is closed first; a failing
    notification afterwards must not stop the run or reopen anything."""
    try:
        notify_sell(*args)
    except Exception as e:
        print_status("NOTIFY_ERROR", f"sell notification failed: {e}")


def close_position(
    symbol: str,
    exit_price: float,
    pnl_pct: Optional[float],
    pnl_usd: Optional[float],
    reason: str,
) -> None:
    """Mark a position as closed in Supabase. Never crashes the bot."""
    global supabase
    if supabase is None:
        _block_symbol(symbol, f"position sold ({reason}) but there is no ledger to close")
        return
    try:
        supabase.table("positions").update({
            "status": "closed",
            "exit_price": exit_price,
            "exit_date": today_key_et(),
            "pnl_pct": round(pnl_pct * 100, 4) if pnl_pct is not None else None,
            "pnl_usd": pnl_usd,
            "close_reason": reason,
            "updated_at": utcnow().isoformat(),
        }).eq("symbol", symbol).eq("status", "open").execute()
    except Exception as e:
        print_status("POSITIONS_ERROR", f"close failed for {symbol}: {e}")
        _block_symbol(symbol, f"position sold ({reason}) but closing the ledger row failed: {e}")



# -----------------------------
# Daily summary + health check
# -----------------------------
_last_summary_date: str = ""  # track so we only send once per day
_last_run_time: datetime = datetime.now(timezone.utc)  # track for stale detection

def maybe_send_daily_summary(
    log_file: str,
    equity: float,
    buying_power: float,
    regime: Optional[str],
) -> None:
    """Send daily summary at ~3:55pm ET and stale alert if bot hasn't run in 2h."""
    global _last_summary_date, _last_run_time, supabase

    now_et = datetime.now(NY_TZ)
    today = today_key_et()

    # Update last run time
    _last_run_time = datetime.now(timezone.utc)

    # Stale check — alert if >2h gap during market hours (9:30-16:00)
    # This runs every cycle so we check the previous gap not current
    # Actually handled by GHA not running — skip for now

    # Daily summary — send once at market close (3:50-4:00pm ET)
    is_close = now_et.hour == 15 and now_et.minute >= 50
    if not is_close or _last_summary_date == today:
        return

    _last_summary_date = today

    # Fetch today's trades from Supabase
    trades_today = 0
    wins = 0
    losses = 0
    pnl_usd = 0.0
    last_run_str = now_et.strftime("%I:%M %p")
    open_positions: list[dict[str, Any]] = []

    if supabase:
        try:
            # Today's closed trades
            # Use UTC date range for today (market hours are 9:30am-4pm ET = 14:30-21:00 UTC)
            today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            result = supabase.table("trades").select("*").eq("side", "SELL").gte(
                "timestamp_utc", f"{today_utc}T00:00:00+00:00"
            ).execute()
            if result.data:
                for t in result.data:
                    t_row: Dict[str, Any] = cast(Dict[str, Any], t)
                    trades_today += 1
                    monitor.trade_count += 1
                    p_val = t_row.get("pnl_percent") or t_row.get("pnl_pct") or 0
                    u_val = t_row.get("pnl_usd") or 0
                    try:
                        u_float = float(str(u_val))
                        p_float = float(str(p_val))
                        pnl_usd += u_float
                    except Exception:
                        p_float = 0.0
                    if p_float >= 0:
                        wins += 1
                    else:
                        losses += 1
            # Open positions
            pos_result = supabase.table("positions").select("symbol,entry_price").eq("status", "open").execute()
            if pos_result.data:
                open_positions = [cast(Dict[str, Any], p) for p in pos_result.data]
        except Exception as e:
            print_status("SUMMARY_ERROR", str(e))

    notify_daily_summary(
        date_str=now_et.strftime("%b %d, %Y"),
        equity=equity,
        buying_power=buying_power,
        open_positions=open_positions,
        trades_today=trades_today,
        wins_today=wins,
        losses_today=losses,
        pnl_today_usd=pnl_usd,
        regime=regime,
        last_run=last_run_str,
        hours_since_run=0.0,
    )
    print_status("DAILY_SUMMARY", f"Sent for {today}")

# -----------------------------
# State (per-symbol) — consolidated from risk.py
# -----------------------------
def load_state() -> Dict[str, Any]:
    """
    Load per-symbol state. Order of preference:
      1. Supabase `bot_state` table  (persists across GHA runs — authoritative)
      2. Local STATE_FILE             (local dev, or Supabase outage)
      3. Empty                        (first run)

    Cooldowns, drawdown peaks, and day-start values must persist across
    runs or the risk controls are no-ops on ephemeral GHA runners.
    """
    global supabase

    # 1. Supabase
    if supabase is not None:
        try:
            res = supabase.table("bot_state").select("symbol,state").execute()
            if res.data:
                symbols_state: Dict[str, Any] = {}
                for row in res.data:
                    row_d: Dict[str, Any] = cast(Dict[str, Any], row)
                    sym = str(row_d.get("symbol") or "").upper().strip()
                    raw_state = row_d.get("state") or {}
                    if sym and isinstance(raw_state, dict):
                        symbols_state[sym] = raw_state
                if symbols_state:
                    state = {"symbols": symbols_state}
                    _merge_file_pending_orders(state)
                    return state
        except Exception as e:
            print_status("STATE_LOAD_SUPABASE_ERROR", str(e))
            # fall through

    # 2. Local file fallback
    return _load_state_file()


def _load_state_file() -> Dict[str, Any]:
    if not os.path.exists(STATE_FILE):
        return {"symbols": {}}
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data: Dict[str, Any] = json.load(f) or {}
        if "symbols" not in data or not isinstance(data["symbols"], dict):
            data["symbols"] = {}
        return data
    except Exception:
        return {"symbols": {}}


def _merge_file_pending_orders(state: Dict[str, Any]) -> None:
    """Re-check R4 (2026-12-23). A working order is recorded in BOTH the local
    file and the bot_state mirror. When the mirror write failed, the mirror
    returned an older row without the order and the next run sold again (3
    runs, 3 SELLs of the same stop-loss). A pending order known to either
    copy is kept: the newer one wins when both have one."""
    file_syms = (_load_state_file().get("symbols") or {})
    for sym, fs in file_syms.items():
        if isinstance(fs, dict) and fs.get("ledger_blocked"):
            # Round 3b: a block known to either copy is kept.
            state["symbols"].setdefault(sym, {}).setdefault("ledger_blocked", fs["ledger_blocked"])
        fp = fs.get("pending_order") if isinstance(fs, dict) else None
        if not isinstance(fp, dict) or not fp.get("order_id"):
            continue
        ss = state["symbols"].setdefault(sym, {})
        sp = ss.get("pending_order")
        if not isinstance(sp, dict) or not sp.get("order_id") or \
                str(fp.get("submitted_at") or "") > str(sp.get("submitted_at") or ""):
            ss["pending_order"] = fp
            print_status("STATE_PENDING_FROM_FILE", f"{sym} order={fp.get('order_id')}")


_LAST_SAVE: Dict[str, bool] = {"mirror": False}


def save_state(state: Dict[str, Any]) -> bool:
    """
    Persist state to BOTH the local file (handy for local dev) AND Supabase
    (the only source that survives a fresh GHA runner). Failures on either
    side are logged but never crash the bot.

    Re-check R4: when a working order is in state and NEITHER copy could be
    written, the next run cannot know the order exists and may sell again.
    That is reported as a critical error so the run is failed and alerts.
    """
    global supabase
    # Round 3b: a ledger block raised this run is kept in state (both copies)
    # until a person clears it.
    for _sym, _why in list(_LEDGER_BLOCKED.items()):
        state.setdefault("symbols", {}).setdefault(_sym, {})["ledger_blocked"] = _why
    _LEDGER_BLOCKED.clear()
    file_ok = True
    mirror_ok = supabase is not None

    # Local file (best-effort — directory may be read-only in some envs)
    try:
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2, sort_keys=True)
        os.replace(tmp, STATE_FILE)
    except Exception as e:
        file_ok = False
        print_status("STATE_SAVE_FILE_ERROR", str(e))

    try:
        mirror_ok = _save_state_mirror(state) and mirror_ok
        _LAST_SAVE["mirror"] = bool(mirror_ok)
    finally:
        pending = [sym for sym, ss in (state.get("symbols") or {}).items()
                   if isinstance(ss, dict) and isinstance(ss.get("pending_order"), dict)]
        if pending and not file_ok and not mirror_ok:
            msg = (f"working order(s) for {pending} could not be saved anywhere; "
                   f"the next run may not see them. Check Public before it runs.")
            print_status("STATE_PENDING_NOT_SAVED", msg)
            try:
                monitor.log_error("pending_order_not_saved", RuntimeError(msg),
                                  severity="critical")
            except Exception:
                pass
    return file_ok or mirror_ok


def _save_state_mirror(state: Dict[str, Any]) -> bool:
    """Write the bot_state mirror. True when written."""
    global supabase
    if supabase is None:
        return False
    try:
        symbols_state: Dict[str, Any] = state.get("symbols", {}) or {}
        rows = [
            {
                "symbol": str(sym).upper(),
                "state": sstate or {},
                "updated_at": utcnow().isoformat(),
            }
            for sym, sstate in symbols_state.items()
            if sym
        ]
        if rows:
            supabase.table("bot_state").upsert(rows, on_conflict="symbol").execute()
        return True
    except Exception as e:
        print_status("STATE_SAVE_SUPABASE_ERROR", str(e))
        return False


def sym_state(state: Dict[str, Any], symbol: str) -> Dict[str, Any]:
    state.setdefault("symbols", {})
    s = state["symbols"].setdefault(symbol, {})
    s.setdefault("day_key_et", "")
    s.setdefault("day_start_value", 0.0)
    s.setdefault("peak_value", 0.0)
    s.setdefault("halt_until_day_key_et", "")
    s.setdefault("cooldown_until", "")  # multi-day cooldown from risk.py
    return s


def should_halt_symbol(sstate: Dict[str, Any]) -> bool:
    # Intra-day halt (e.g. after a stop loss fires today)
    halt_key = (sstate.get("halt_until_day_key_et") or "").strip()
    if halt_key and today_key_et() <= halt_key:
        return True
    # Multi-day cooldown (LOSS_COOLDOWN_DAYS from risk.py)
    cooldown = (sstate.get("cooldown_until") or "").strip()
    if cooldown:
        try:
            until_dt = datetime.fromisoformat(cooldown).replace(tzinfo=None)
            if datetime.now(timezone.utc).replace(tzinfo=None) < until_dt:
                return True
        except Exception:
            pass
    return False


def trigger_cooldown(sstate: Dict[str, Any], cooldown_days: int) -> None:
    """Put a symbol into multi-day cooldown after a loss (from risk.py)."""
    until = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=cooldown_days)
    sstate["cooldown_until"] = until.isoformat()


# -----------------------------
# Withdrawal glide path / exposure caps
# -----------------------------
def parse_withdraw_date_env() -> Optional[date]:
    raw = os.getenv("WITHDRAW_DATE")
    if not raw:
        return None
    raw = raw.strip()
    try:
        return datetime.strptime(raw, "%Y-%m-%d").date()
    except Exception:
        raise RuntimeError("WITHDRAW_DATE must be YYYY-MM-DD (e.g., 2026-05-10)")


def days_until_withdraw(withdraw_date: Optional[date]) -> Optional[int]:
    if not withdraw_date:
        return None
    return (withdraw_date - today_date_et()).days


def compute_max_exposure(
    days_left: Optional[int], *, early: float, mid: float, late: float, lockdown_days: int
) -> float:
    if days_left is None:
        return early
    if days_left <= lockdown_days:
        return 0.0
    if days_left <= 30:
        return late
    if days_left <= 60:
        return mid
    return early


# -----------------------------
# HTTP retry helper (for read-only API calls — NEVER used for order POSTs)
# -----------------------------
def _http_with_retry(
    method: str,
    url: str,
    *,
    headers: Optional[Dict[str, str]] = None,
    json_body: Optional[Dict[str, Any]] = None,
    timeout: int = 30,
    max_attempts: int = 3,
    label: str = "",
) -> requests.Response:
    """
    Retry transient network errors and 5xx responses with exponential backoff.
    Never retries 4xx (those are deterministic — auth, validation, idempotency).
    NEVER call this for order placement; idempotency on Public is per-orderId
    not per-attempt, and a duplicate would mean a duplicate fill.
    """
    last_exc: Optional[Exception] = None
    for attempt in range(max_attempts):
        try:
            resp = requests.request(
                method.upper(),
                url,
                headers=headers,
                json=json_body,
                timeout=timeout,
            )
            # Retry only on 5xx
            if 500 <= resp.status_code < 600 and attempt < max_attempts - 1:
                wait = 2 ** attempt
                print_status("HTTP_RETRY",
                    f"{label} {method} {resp.status_code} attempt={attempt + 1}/{max_attempts} backoff={wait}s body={resp.text[:200]}")
                time.sleep(wait)
                continue
            return resp
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as e:
            last_exc = e
            if attempt < max_attempts - 1:
                wait = 2 ** attempt
                print_status("HTTP_RETRY",
                    f"{label} {method} network_error={type(e).__name__} attempt={attempt + 1}/{max_attempts} backoff={wait}s")
                time.sleep(wait)
                continue
            raise
    # Exhausted without returning a response (only via continue path on 5xx)
    if last_exc is not None:
        raise last_exc
    raise RuntimeError(f"{label} {method} {url}: retry loop exited without response")


# -----------------------------
# Token Manager
# -----------------------------
@dataclass
class AccessToken:
    token: str
    expires_at_utc: datetime


class PublicAuth:
    def __init__(self, secret: str, validity_minutes: int, log_file: str):
        self.secret = secret
        self.validity_minutes = validity_minutes
        self.log_file = log_file
        self._access: Optional[AccessToken] = None

    def _fetch_token(self) -> AccessToken:
        resp = _http_with_retry(
            "POST",
            AUTH_URL,
            headers={"Content-Type": "application/json"},
            json_body={"secret": self.secret, "validityInMinutes": self.validity_minutes},
            timeout=30,
            label="auth",
        )
        if not resp.ok:
            # Log status + body so misconfig (bad secret, IP block, etc.) is visible
            print_status("AUTH_ERROR", f"status={resp.status_code} body={resp.text[:500]}")
        resp.raise_for_status()
        token = resp.json()["accessToken"]
        expires_at = utcnow() + timedelta(minutes=max(1, self.validity_minutes - 2))
        return AccessToken(token=token, expires_at_utc=expires_at)

    def get_token(self) -> str:
        if self._access is None or utcnow() >= self._access.expires_at_utc:
            self._access = self._fetch_token()
            append_log(self.log_file, "TOKEN_REFRESHED", details="New access token obtained.")
            print_status("TOKEN_REFRESHED")
        return self._access.token

    def auth_headers(self) -> Dict[str, str]:
        return {"Authorization": f"Bearer {self.get_token()}"}


# -----------------------------
# Public API Client
# -----------------------------
# Round 3 (2026-12-23): explicit, expected account only. Identical copies live
# in league_core/public_api/auth.py, bots/stock_momentum_v1/bot.py and
# bots/crypto_ema_atr_v1/crypto_bot/exchange/public_api.py (the bots also run
# standalone); league_core/_account_guard_smoke.py checks they agree.
def select_trading_account(accounts, pinned, no_bot_csv):
    """Pure. (account_id, "") when allowed, else (None, reason). Never falls
    back to the first account. Rules: PUBLIC_ACCOUNT_ID set; account list
    readable; pin in it; pin not in PUBLIC_ACCOUNT_IDS_NO_BOT (accounts no bot
    may trade or count, e.g. one run by another app); when the key sees more
    than one account, PUBLIC_ACCOUNT_IDS_NO_BOT must be set, so the accounts
    to leave alone are stated, not assumed; account type, when reported, is
    BROKERAGE."""
    pinned = (pinned or "").strip()
    no_bot = {x.strip() for x in (no_bot_csv or "").split(",") if x.strip()}
    if not pinned:
        return None, "PUBLIC_ACCOUNT_ID is not set; no fallback to the first account"
    if pinned in no_bot:
        return None, "PUBLIC_ACCOUNT_ID is listed in PUBLIC_ACCOUNT_IDS_NO_BOT"
    if accounts is None:
        return None, "account list could not be read, so the pinned account is unverified"
    accts = [a for a in accounts if isinstance(a, dict)]
    match = [a for a in accts if str(a.get("accountId") or "") == pinned]
    if not match:
        return None, "PUBLIC_ACCOUNT_ID is not in this key's account list"
    if len(accts) > 1 and not no_bot:
        return None, ("this key sees several accounts and PUBLIC_ACCOUNT_IDS_NO_BOT is "
                      "not set; list the accounts no bot may touch")
    atype = str(match[0].get("accountType") or "").upper()
    if atype and atype != "BROKERAGE":
        return None, f"PUBLIC_ACCOUNT_ID is a {atype} account, not BROKERAGE"
    return pinned, ""


class PublicClient:
    def __init__(self, auth: PublicAuth, log_file: str, *, dry_run: bool = False):
        self.auth = auth
        self.log_file = log_file
        self.dry_run = dry_run
        # Round 3c (reviewer P1): set by run_live_cycle. on_submit(side, symbol,
        # order_id, payload) records and SAVES the order as pending before the
        # POST; it raises if it cannot, and then nothing is sent.
        # on_refused(symbol, order_id) drops it after a definite 4xx refusal.
        self.on_submit = None
        self.on_refused = None
        self._account_id: Optional[str] = None

    def get_account_id(self) -> str:
        """
        Resolve the Public brokerage accountId to use for every trading call.

        A single Public personal access token can authenticate against MULTIPLE
        brokerage accounts (e.g. if the user has opened a second brokerage
        account under the same login). The /account endpoint then returns an
        array, and picking accounts[0] is fragile — order is not guaranteed
        and a newly-opened empty account can shadow the real one, causing the
        bot to read equity=0 / positions=[] and silently skip every TP/SL.

        Round 3 (2026-12-23): only the explicitly pinned PUBLIC_ACCOUNT_ID,
        checked by select_trading_account. No sole-brokerage or accounts[0]
        fallback; anything else raises and no order is placed.
        """
        if self._account_id:
            return self._account_id
        resp = _http_with_retry(
            "GET", ACCOUNT_URL,
            headers=self.auth.auth_headers(),
            timeout=30, label="account",
        )
        if not resp.ok:
            print_status("ACCOUNT_ERROR", f"status={resp.status_code} body={resp.text[:500]}")
        resp.raise_for_status()
        accounts: list[dict[str, Any]] = resp.json().get("accounts") or []
        if not accounts:
            raise RuntimeError("No accounts returned from Public.")

        # Compact diagnostic summary of every account the token can see.
        # Helps the user pick the right PUBLIC_ACCOUNT_ID without leaking
        # full IDs (mask all but last 4 chars).
        def _mask(aid: str) -> str:
            s = str(aid)
            return s if len(s) <= 4 else f"...{s[-4:]}"
        summary = ", ".join(
            f"{_mask(a.get('accountId', ''))}({a.get('accountType', '?')}/"
            f"{a.get('brokerageAccountType', '?')})"
            for a in accounts
        )

        # Round 3 (2026-12-23): explicit, expected account only; no
        # sole-brokerage or accounts[0] fallback. See select_trading_account.
        pinned = (os.environ.get("PUBLIC_ACCOUNT_ID") or "").strip()
        acct, why = select_trading_account(accounts, pinned,
                                           os.environ.get("PUBLIC_ACCOUNT_IDS_NO_BOT"))
        if not acct:
            append_log(self.log_file, "ACCOUNT_REFUSED",
                       details=f"{why}; accounts=[{summary}]")
            raise RuntimeError(f"Refusing to trade: {why}. Available: [{summary}]")
        chosen = next(a for a in accounts if str(a.get("accountId") or "") == acct)
        selection_reason = "env:PUBLIC_ACCOUNT_ID"

        self._account_id = str(chosen["accountId"])
        append_log(
            self.log_file, "ACCOUNT_LOADED",
            details=(
                f"selected={_mask(self._account_id)} "
                f"type={chosen.get('accountType', '?')}/"
                f"{chosen.get('brokerageAccountType', '?')} "
                f"reason={selection_reason} available=[{summary}]"
            ),
        )
        print_status("ACCOUNT_LOADED",
            f"selected={_mask(self._account_id)} reason={selection_reason}")
        return self._account_id

    def get_portfolio_v2(self) -> Dict[str, Any]:
        account_id = self.get_account_id()
        resp = _http_with_retry(
            "GET",
            PORTFOLIO_V2_URL_TMPL.format(accountId=account_id),
            headers=self.auth.auth_headers(),
            timeout=30, label="portfolio",
        )
        if not resp.ok:
            print_status("PORTFOLIO_ERROR", f"status={resp.status_code} body={resp.text[:500]}")
        resp.raise_for_status()
        return resp.json()

    def get_quotes(self, instruments: List[Dict[str, str]]) -> Dict[str, Any]:
        account_id = self.get_account_id()
        resp = _http_with_retry(
            "POST",
            QUOTES_URL_TMPL.format(accountId=account_id),
            headers={**self.auth.auth_headers(), "Content-Type": "application/json"},
            json_body={"instruments": instruments},
            timeout=30, label="quotes",
        )
        if not resp.ok:
            print_status("QUOTES_ERROR", f"status={resp.status_code} body={resp.text[:500]}")
        resp.raise_for_status()
        return resp.json()

    def deterministic_order_id(self, account_id: str, side: str, symbol: str) -> str:
        now_min = datetime.now(NY_TZ).strftime("%Y-%m-%d-%H-%M")
        seed = f"{account_id}:{now_min}:{side}:{symbol}"
        return str(uuid.uuid5(uuid.NAMESPACE_DNS, seed))

    # ── Pre-trade safety (added 2026-07-25) ────────────────────────────────
    #
    # Runs Public's preflight endpoint before placing an order.
    #
    #   BUY  -> GATED. A definitive negative raises PreTradeBlocked.
    #   SELL -> NEVER GATED. place_market_sell_quantity is the exit path for
    #           the DAILY_LOSS_LIMIT kill switch, the MAX_DRAWDOWN kill
    #           switch, dynamic stop-loss and dynamic take-profit. Blocking
    #           it on an API hiccup could strand a losing position. We log
    #           the preflight estimates and place the order regardless.
    #
    # Mirrors league_core/public_api/equities.py. Note we do NOT send a
    # `useMargin` field: Public's changelog (2026-06-16) announced it, but
    # as of 2026-07-25 it is absent from the documented request schema for
    # both place-order and preflight, and from the official equity-order
    # guide. Cash-only is enforced from the preflight RESPONSE instead,
    # which is documented behavior.
    #
    # Env flags, read at call time:
    #   EQUITIES_PREFLIGHT         default true   — run preflight at all
    #   EQUITIES_CASH_ONLY         default true   — refuse margin-consuming BUYs
    #   EQUITIES_PREFLIGHT_STRICT  default false  — also refuse when the
    #                                               preflight CALL fails
    # On Fly, set these with the STOCK_ prefix (auto-stripped per-job by
    # agent_runner/scheduler.py) to tune this bot independently of the
    # league_core client used by etf_rotation_v1.

    @staticmethod
    def _pre_env_flag(name: str, default: bool) -> bool:
        raw = (os.getenv(name) or "").strip().lower()
        if not raw:
            return default
        return raw in ("1", "true", "yes", "on")

    @staticmethod
    def _pre_to_float(v: Any) -> Optional[float]:
        """Public returns numerics as JSON strings. Coerce, or None."""
        if v is None:
            return None
        try:
            return float(str(v))
        except (TypeError, ValueError):
            return None

    def _cash_only_buying_power(self) -> Optional[float]:
        """Read buyingPower.cashOnlyBuyingPower from portfolio v2.
        None means 'unknown' (never treated as zero)."""
        try:
            portfolio = self.get_portfolio_v2()
        except Exception as e:  # noqa: BLE001
            print_status("PREFLIGHT_PORTFOLIO_ERROR", f"{e}")
            return None
        bp = (portfolio or {}).get("buyingPower") or {}
        return self._pre_to_float(bp.get("cashOnlyBuyingPower"))

    def preflight_single_leg(
        self,
        symbol: str,
        side: str,
        amount_usd: Optional[float] = None,
        quantity: Optional[float] = None,
    ) -> Dict[str, Any]:
        """POST Public's preflight endpoint. NEVER raises.

        Returns {"ok": bool, "status": int|None, "body": dict|None,
                 "error": str|None}.
        """
        try:
            account_id = self.get_account_id()
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "status": None, "body": None,
                    "error": f"account_id_unresolved: {e}"}

        # Same body as an order, minus orderId. validateOrder defaults true.
        payload: Dict[str, Any] = {
            "instrument": {"symbol": symbol, "type": "EQUITY"},
            "orderSide": side,
            "orderType": "MARKET",
            "expiration": {"timeInForce": "DAY"},
        }
        if amount_usd is not None:
            payload["amount"] = f"{round(float(amount_usd), 2):.2f}"
        if quantity is not None:
            payload["quantity"] = format_equity_quantity(quantity)

        try:
            resp = requests.post(
                PREFLIGHT_URL_TMPL.format(accountId=account_id),
                headers={**self.auth.auth_headers(), "Content-Type": "application/json"},
                json=payload,
                timeout=15,
            )
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "status": None, "body": None,
                    "error": f"network_error: {e}"}

        if resp.status_code >= 400:
            print_status(
                "PREFLIGHT_REJECTED",
                f"{side} {symbol} status={resp.status_code} body={resp.text[:300]}",
            )
            return {"ok": False, "status": resp.status_code, "body": None,
                    "error": f"http_{resp.status_code}"}
        try:
            return {"ok": True, "status": resp.status_code,
                    "body": resp.json(), "error": None}
        except Exception:  # noqa: BLE001
            return {"ok": False, "status": resp.status_code, "body": None,
                    "error": "non_json_response"}

    def _preflight_details(self, body: Dict[str, Any],
                           cash_bp: Optional[float]) -> Dict[str, Any]:
        """Flatten the preflight response into loggable numbers. Pure."""
        mi = body.get("marginImpact") or {}
        mr = body.get("marginRequirement") or {}
        ss = body.get("shortSelling") or {}
        return {
            "order_value":              self._pre_to_float(body.get("orderValue")),
            "estimated_cost":           self._pre_to_float(body.get("estimatedCost")),
            "estimated_proceeds":       self._pre_to_float(body.get("estimatedProceeds")),
            "buying_power_requirement": self._pre_to_float(body.get("buyingPowerRequirement")),
            "estimated_commission":     self._pre_to_float(body.get("estimatedCommission")),
            "margin_usage_impact":      self._pre_to_float(mi.get("marginUsageImpact")),
            "initial_margin_req":       self._pre_to_float(mi.get("initialMarginRequirement")),
            "long_initial_req":         self._pre_to_float(mr.get("longInitialRequirement")),
            "short_availability":       ss.get("availability"),
            "cash_buying_power":        cash_bp,
        }

    def pre_trade_check_buy(self, symbol: str, amount_usd: float) -> None:
        """Gate a BUY. Raises PreTradeBlocked on a definitive negative.
        Returns None (allow) otherwise.

        Failure semantics:
          * preflight 4xx      -> Public evaluated and said no. ALWAYS raise.
          * preflight call err -> couldn't check. Raise only if
                                  EQUITIES_PREFLIGHT_STRICT. Default is to
                                  proceed: Public still enforces buying power
                                  at placement, and the bot's own risk envs
                                  (MAX_ORDER_AMOUNT_USD, exposure caps, etc.)
                                  already gated this order upstream.
          * missing/garbage numerics -> never blocks.
        """
        if not self._pre_env_flag("EQUITIES_PREFLIGHT", True):
            return
        cash_only = self._pre_env_flag("EQUITIES_CASH_ONLY", True)
        strict = self._pre_env_flag("EQUITIES_PREFLIGHT_STRICT", False)

        pf = self.preflight_single_leg(symbol, "BUY", amount_usd=amount_usd)
        if not pf["ok"]:
            err = str(pf.get("error") or "")
            if err.startswith("http_4"):
                raise PreTradeBlocked(
                    f"BUY {symbol} declined by preflight validation ({err})")
            if strict:
                raise PreTradeBlocked(
                    f"BUY {symbol} declined — preflight unavailable ({err}) "
                    f"and EQUITIES_PREFLIGHT_STRICT=true")
            print_status("PREFLIGHT_UNAVAILABLE",
                         f"BUY {symbol} ({err}); proceeding (strict=false)")
            return

        cash_bp = self._cash_only_buying_power() if cash_only else None
        d = self._preflight_details(pf["body"] or {}, cash_bp)
        # Stash for log_trade() to attach to the League bot_trades row.
        # Set BEFORE the refusal checks below so a blocked order still
        # leaves evidence of why in the logs; the entry is popped on read
        # and simply expires unused if no trade follows.
        _LAST_PREFLIGHT[(symbol or "").upper()] = d
        print_status(
            "PREFLIGHT_BUY",
            f"{symbol} cost={d['estimated_cost']} bpr={d['buying_power_requirement']} "
            f"margin_impact={d['margin_usage_impact']} cash_bp={d['cash_buying_power']}",
        )
        if not cash_only:
            return

        for key in ("margin_usage_impact", "initial_margin_req", "long_initial_req"):
            val = d[key]
            if val is not None and val > 0:
                raise PreTradeBlocked(
                    f"BUY {symbol} declined — would consume margin "
                    f"({key}={val}); EQUITIES_CASH_ONLY=true")

        bpr = d["buying_power_requirement"]
        if bpr is not None and cash_bp is not None and bpr > cash_bp:
            raise PreTradeBlocked(
                f"BUY {symbol} declined — buying power requirement {bpr} "
                f"exceeds cash-only buying power {cash_bp}")

    def log_preflight_sell(self, symbol: str, quantity: float) -> None:
        """Preflight a SELL for VISIBILITY ONLY. Never raises, never blocks.

        Intentionally advisory: this same code path serves the
        DAILY_LOSS_LIMIT and MAX_DRAWDOWN kill switches plus stop-loss and
        take-profit exits. An exit must always be attempted.
        """
        if not self._pre_env_flag("EQUITIES_PREFLIGHT", True):
            return
        try:
            pf = self.preflight_single_leg(symbol, "SELL", quantity=quantity)
            if not pf["ok"]:
                print_status("PREFLIGHT_SELL_SKIPPED",
                             f"{symbol} ({pf.get('error')}) — placing anyway")
                return
            d = self._preflight_details(pf["body"] or {}, None)
            print_status(
                "PREFLIGHT_SELL",
                f"{symbol} proceeds={d['estimated_proceeds']} "
                f"commission={d['estimated_commission']} (advisory only)",
            )
        except Exception as e:  # noqa: BLE001 - advisory path must never break an exit
            print_status("PREFLIGHT_SELL_ERROR", f"{symbol} {e} — placing anyway")

    def place_market_buy_amount(self, symbol: str, amount_usd: float) -> Dict[str, Any]:
        if amount_usd <= 0:
            raise ValueError("amount_usd must be > 0")
        account_id = self.get_account_id()
        order_id = self.deterministic_order_id(account_id, "BUY", symbol)
        notional = round(amount_usd, 2)
        payload: Dict[str, Any] = {
            "orderId": order_id,
            "instrument": {"symbol": symbol, "type": "EQUITY"},
            "orderSide": "BUY",
            "orderType": "MARKET",
            "expiration": {"timeInForce": "DAY"},
            "amount": f"{notional:.2f}",
        }
        if self.dry_run:
            return {"orderId": order_id, "response": {"dry_run": True, "payload": payload}}
        # Gate the BUY. Raises PreTradeBlocked on a definitive negative,
        # which the caller's `except Exception` skips cleanly — no phantom
        # position, no trade row. Runs AFTER the dry_run short-circuit so
        # dry runs stay offline.
        self.pre_trade_check_buy(symbol, notional)
        return self._submit_order(account_id, payload, "BUY", symbol)

    def get_fill_price(self, order_id: str, log_file: str = "") -> Optional[float]:
        """
        Fetch actual fill price for a completed order.
        Retries up to 4 times with 2s waits (8s total) to allow order to settle.
        Logs the full response to bot_logs so we can discover Public's exact field names.
        Returns None if unavailable — caller marks entry as estimated.
        """
        account_id = self.get_account_id()
        url = f"{ORDER_URL_TMPL.format(accountId=account_id)}/{order_id}"
        last_data: Dict[str, Any] = {}

        for attempt in range(4):
            try:
                # First attempt: try immediately. Subsequent attempts: 2s backoff so
                # an instantly-filled order doesn't pay a 2s latency tax.
                if attempt > 0:
                    time.sleep(2)
                resp = requests.get(url, headers=self.auth.auth_headers(), timeout=15)

                if resp.status_code != 200:
                    print_status("FILL_PRICE_ERROR", f"order={order_id} status={resp.status_code} attempt={attempt+1}")
                    continue

                data: Dict[str, Any] = resp.json()
                last_data = data

                # Log full response on first attempt so we can see Public's fields
                if attempt == 0 and log_file:
                    import json as _json
                    append_log(log_file, "ORDER_RESPONSE", symbol="",
                        details=f"order_id={order_id} keys={list(data.keys())} raw={_json.dumps(data)[:500]}")

                # Try all known field names at top level
                for field in ("averagePrice", "avgFillPrice", "fillPrice", "averageFillPrice",
                               "price", "filledPrice", "executedPrice", "avgPrice",
                               "filled_price", "fill_price", "average_price"):
                    val = data.get(field)
                    if val is not None:
                        try:
                            fp = float(str(val))  # type: ignore[arg-type]
                            if fp > 0:
                                print_status("FILL_PRICE", f"order={order_id} field={field} price={fp:.4f}")
                                return fp
                        except Exception:
                            pass

                # Try nested objects
                for key in ("order", "fill", "execution", "orderExecution", "fills"):
                    nested_raw = data.get(key)
                    if not isinstance(nested_raw, dict):
                        continue
                    nested: Dict[str, Any] = nested_raw
                    for field in ("avgFillPrice", "fillPrice", "price",
                                   "executedPrice", "averagePrice", "avgPrice"):
                        val = nested.get(field)
                        if val is not None:
                            try:
                                fp = float(str(val))  # type: ignore[arg-type]
                                if fp > 0:
                                    print_status("FILL_PRICE", f"order={order_id} nested={key}.{field} price={fp:.4f}")
                                    return fp
                            except Exception:
                                pass

                # Check if filled — if so averagePrice should be present, no point retrying
                status = str(data.get("status") or data.get("orderStatus") or "unknown")
                if status.upper() == "FILLED":
                    # Order filled but no price parsed — log exact value for debugging
                    print_status("FILL_PRICE_PARSE_MISS",
                        f"order={order_id} FILLED but no price parsed. averagePrice={data.get('averagePrice')} keys={list(data.keys())}")
                    break
                print_status("FILL_PRICE_RETRY", f"order={order_id} status={status} attempt={attempt+1}/4 keys={list(data.keys())}")

            except Exception as e:
                print_status("FILL_PRICE_EXCEPTION", f"order={order_id} attempt={attempt+1} err={e}")

        # Log that we couldn't find fill price so it shows in bot logs
        if log_file:
            import json as _json
            append_log(log_file, "FILL_PRICE_UNKNOWN", symbol="",
                details=f"order_id={order_id} could not find fill price — entry marked as estimated. keys={list(last_data.keys())}")
        print_status("FILL_PRICE_UNKNOWN", f"order={order_id} — using estimated price")
        return None

    def get_order_outcome(self, order_id: str) -> Dict[str, Any]:
        """Poll GET /order/{order_id} until terminal or 4 attempts (2s apart).
        Returns classify_order() of the last body; pending if none."""
        last = classify_order(None)
        if not order_id:
            return last
        account_id = self.get_account_id()
        url = f"{ORDER_URL_TMPL.format(accountId=account_id)}/{order_id}"
        for attempt in range(4):
            if attempt > 0:
                time.sleep(2)
            try:
                resp = requests.get(url, headers=self.auth.auth_headers(), timeout=15)
            except Exception as e:  # noqa: BLE001
                print_status("ORDER_POLL_EXCEPTION", f"order={order_id} attempt={attempt+1} err={e}")
                continue
            if resp.status_code != 200:
                print_status("ORDER_POLL_ERROR", f"order={order_id} status={resp.status_code} attempt={attempt+1}")
                continue
            try:
                data = resp.json()
            except Exception:  # noqa: BLE001
                continue
            last = classify_order(data)
            if last["terminal"]:
                break
        return last

    def _submit_order(self, account_id: str, payload: Dict[str, Any], side: str,
                      symbol: str) -> Dict[str, Any]:
        """POST one order. A definite refusal (4xx other than 408) raises as
        before. When the answer is lost (network error, timeout, 408, 5xx,
        unreadable 2xx) Public may still have accepted the order, so it
        returns the orderId with submission_unknown=True instead of raising:
        confirm_sell/confirm_buy then look the order up, and an order Public
        cannot find yet is recorded as working (never resent; it escalates
        after PENDING_LOOKUP_FAILURES_ESCALATE runs). Round 3, reviewer B4/B5."""
        order_id = str(payload["orderId"])
        on_submit = getattr(self, "on_submit", None)
        if on_submit is not None:
            on_submit(side, symbol, order_id, payload)
        why = ""
        try:
            resp = requests.post(
                ORDER_URL_TMPL.format(accountId=account_id),
                headers={**self.auth.auth_headers(), "Content-Type": "application/json"},
                json=payload,
                timeout=30,
            )
        except requests.RequestException as e:
            why = f"no answer ({type(e).__name__})"
        else:
            if resp.status_code == 408 or resp.status_code >= 500:
                why = f"HTTP {resp.status_code}"
            elif not resp.ok:
                print_status("ORDER_RESPONSE_ERROR",
                             f"{side} {symbol} status={resp.status_code} body={resp.text[:500]}")
                on_refused = getattr(self, "on_refused", None)
                if on_refused is not None:
                    on_refused(symbol, order_id)
                resp.raise_for_status()
            else:
                try:
                    return {"orderId": order_id, "response": resp.json()}
                except ValueError:
                    why = "unreadable 2xx answer"
        print_status("ORDER_SUBMISSION_UNKNOWN",
                     f"{side} {symbol} order={order_id}: {why}; looking it up, not resending")
        monitor.log_error("order_submission_unknown",
                          RuntimeError(f"{side} {order_id}: {why}"), symbol=symbol,
                          severity="warning")
        return {"orderId": order_id, "response": None, "submission_unknown": True}

    def place_market_sell_quantity(self, symbol: str, quantity: float) -> Dict[str, Any]:
        if quantity <= 0:
            raise ValueError("quantity must be > 0")
        qty_str = format_equity_quantity(quantity)
        if qty_str is None:
            raise ValueError(f"quantity {quantity!r} rounds to 0 at {EQUITY_QTY_DECIMALS} decimals")
        account_id = self.get_account_id()
        order_id = self.deterministic_order_id(account_id, "SELL", symbol)
        payload: Dict[str, Any] = {
            "orderId": order_id,
            "instrument": {"symbol": symbol, "type": "EQUITY"},
            "orderSide": "SELL",
            "orderType": "MARKET",
            "expiration": {"timeInForce": "DAY"},
            "quantity": qty_str,
        }
        if self.dry_run:
            return {"orderId": order_id, "response": {"dry_run": True, "payload": payload}}
        # ADVISORY ONLY — logs preflight estimates, never blocks. This path
        # serves the DAILY_LOSS_LIMIT and MAX_DRAWDOWN kill switches plus
        # stop-loss and take-profit exits; an exit must always be attempted.
        self.log_preflight_sell(symbol, quantity)
        return self._submit_order(account_id, payload, "SELL", symbol)


# -----------------------------
# Order outcome (added 2026-12-23, review F2)
# -----------------------------
# Public's place-order docs: a 200 "confirms submission, not execution".
# The bot used to book every accepted SELL as a completed exit (trade row
# with PnL, position closed, entry state cleared) and every accepted BUY as
# a fill. A sell Public then rejected left the shares held but forgotten.
# Exits and entries are now booked only from the order's outcome:
#   filled  -> booked as before, at Public's average price
#   partial -> the filled part is booked as a trade; position stays open
#   failed  -> nothing booked; ORDER_NOT_FILLED, counted as an error
#   pending -> nothing booked yet; sstate["pending_order"] records it,
#              reconcile_pending_orders() resolves it next cycle, and both
#              the exit and the entry loop leave that symbol alone meanwhile.

ORDER_TERMINAL_STATUSES = frozenset({
    "FILLED", "CANCELLED", "QUEUED_CANCELLED", "REJECTED", "EXPIRED", "REPLACED",
})
_FILL_PRICE_KEYS = ("averagePrice", "avgFillPrice", "fillPrice", "averageFillPrice",
                    "filledPrice", "executedPrice", "avgPrice")
_ENTRY_STATE_KEYS = ("entry_price", "entry_amount", "entry_day", "entry_date",
                     "entry_qty", "peak_value", "day_start_value", "baseline_qty")


def _pos_finite(v: Any) -> float:
    try:
        f = float(str(v))
    except Exception:
        return 0.0
    return f if f == f and f not in (float("inf"),) and f > 0 else 0.0


def classify_order(data: Any) -> Dict[str, Any]:
    """Pure: one GET /order/{id} body -> outcome dict. Mirrors
    league_core.public_api.equities.classify_order. Unparseable -> pending."""
    d: Dict[str, Any] = data if isinstance(data, dict) else {}
    status = str(d.get("status") or d.get("orderStatus") or "").upper()
    filled = _pos_finite(d.get("filledQuantity"))
    if status == "FILLED" and filled <= 0:
        filled = _pos_finite(d.get("quantity"))
    avg: Optional[float] = None
    if filled > 0:
        for k in _FILL_PRICE_KEYS:
            p = _pos_finite(d.get(k))
            if p > 0:
                avg = p
                break
    terminal = status in ORDER_TERMINAL_STATUSES
    if status == "FILLED" and filled <= 0:
        terminal = False  # FILLED with no quantity: never treat as unfilled
    if status == "FILLED" and filled > 0:
        outcome = "filled"
    elif filled > 0:
        outcome = "partial"
    elif terminal:
        outcome = "failed"
    else:
        outcome = "pending"
    return {"outcome": outcome, "status": status or "UNKNOWN",
            "filled_quantity": filled, "average_price": avg,
            "terminal": terminal, "reject_reason": d.get("rejectReason"),
            "found": bool(status)}


# Re-check R5 (2026-12-23): a working order Public cannot find, or one that
# stays working for days, used to block its symbol (including the stop-loss)
# with a warning every run and no limit. Waiting stays the rule (resubmitting
# could sell twice; cancelling is a person's call), but after
# PENDING_LOOKUP_FAILURES_ESCALATE consecutive runs without Public finding the
# order (default 3) or PENDING_ORDER_ESCALATE_HOURS since submission (default
# 72, covering a long weekend) the run logs a CRITICAL "order_stuck" error, so
# it is failed and the health monitor alerts a person.
PENDING_LOOKUP_FAILURES_ESCALATE = int(float(os.getenv("PENDING_LOOKUP_FAILURES_ESCALATE", "3") or 3))
PENDING_ORDER_ESCALATE_HOURS = float(os.getenv("PENDING_ORDER_ESCALATE_HOURS", "72") or 72)


def _pending_stuck(p: Dict[str, Any]) -> Optional[str]:
    if int(p.get("lookup_failures") or 0) >= PENDING_LOOKUP_FAILURES_ESCALATE:
        return f"Public could not find the order on {p['lookup_failures']} consecutive runs"
    try:
        since = datetime.fromisoformat(str(p.get("submitted_at"))).replace(tzinfo=None)
    except (TypeError, ValueError):
        return None
    hours = (utcnow().replace(tzinfo=None) - since).total_seconds() / 3600.0
    if hours >= PENDING_ORDER_ESCALATE_HOURS:
        return f"order still working after {hours:.0f} hours"
    return None


def _drop_presubmit(sstate: Dict[str, Any], order_id: str) -> None:
    """Round 3c: the record saved before the POST is resolved here."""
    p = sstate.get("pending_order")
    if isinstance(p, dict) and str(p.get("order_id")) == str(order_id):
        sstate.pop("pending_order", None)


def presubmit_hooks(client: "PublicClient", state: Dict[str, Any]) -> None:
    """Round 3c (reviewer P1): record each live order as pending and save
    state BEFORE the POST. A run that dies after the POST leaves the order
    in state, so the next run looks it up (reconcile_pending_orders)
    instead of sending another. If neither state copy can be written,
    nothing is sent (the caller's per-order error handling skips it)."""
    def on_submit(side: str, sym: str, order_id: str, payload: Dict[str, Any]) -> None:
        ss = sym_state(state, sym)
        ss["pending_order"] = {
            "order_id": order_id, "side": side,
            "qty": _pos_finite(payload.get("quantity")) or None,
            "amount": _pos_finite(payload.get("amount")) or None,
            "strategy": "presubmit", "filled_booked": 0.0,
            "entry_price": ss.get("entry_price"),
            "submitted_at": utcnow().isoformat(), "cooldown_days": None,
            "lookup_failures": 0,
        }
        _LAST_SAVE["mirror"] = False
        saved = save_state(state)
        if saved and supabase is not None and not _LAST_SAVE["mirror"]:
            # Round 3d: on Fly the local file is lost when the machine
            # restarts and the restarted run reads the bot_state mirror, so
            # the pre-send record must reach the mirror whenever there is one.
            saved = False
        if not saved:
            ss.pop("pending_order", None)
            raise RuntimeError(f"{side} {sym}: order record could not be saved; not sent")

    def on_refused(sym: str, order_id: str) -> None:
        _drop_presubmit(sym_state(state, sym), order_id)
        save_state(state)

    client.on_submit = on_submit
    client.on_refused = on_refused


def _order_not_filled(o: Dict[str, Any], order_id: str, sym: str, side: str,
                      qty: Optional[float], amount: Optional[float], strategy: str,
                      log_file: str, sstate: Dict[str, Any],
                      entry_price: Optional[float],
                      cooldown_days: Optional[int] = None) -> None:
    """Book the filled part (if any) and record a non-FILLED order.

    cooldown_days: set by the loss exits (daily_loss_limit, max_drawdown,
    dynamic_sl). It travels with a working order so the cooldown is applied
    when the order fills later, not only when it fills at once (re-check R2)."""
    if o["terminal"]:
        _drop_presubmit(sstate, order_id)
    filled = float(o["filled_quantity"] or 0.0)
    price = o["average_price"]
    booked = 0.0
    if filled > 0 and price:
        booked = filled
        if side == "SELL":
            pnl_pct = ((price - entry_price) / entry_price) if entry_price else None
            pnl_usd = ((price - entry_price) * filled) if entry_price else None
            log_trade(symbol=sym, side="SELL", entry_price=entry_price, exit_price=price,
                      pnl_pct=pnl_pct, pnl_usd=pnl_usd, amount_usd=filled * price,
                      strategy=f"{strategy}_partial", order_id=order_id)
        else:
            log_trade(symbol=sym, side="BUY", entry_price=price, exit_price=None,
                      pnl_pct=None, pnl_usd=None, amount_usd=filled * price,
                      strategy=f"{strategy}_partial", order_id=order_id)
    event = {"partial": "ORDER_PARTIAL", "failed": "ORDER_NOT_FILLED"}.get(
        o["outcome"], "ORDER_PENDING")
    if not o["terminal"]:
        sstate["pending_order"] = {
            "order_id": order_id, "side": side, "qty": qty, "amount": amount,
            "strategy": strategy, "filled_booked": booked,
            "entry_price": entry_price, "submitted_at": utcnow().isoformat(),
            "cooldown_days": cooldown_days,
            "lookup_failures": 0 if o.get("found") else 1,
        }
    if side == "SELL" and booked > 0:
        reduce_recorded_quantity(sym, sstate, booked)
    if o["terminal"] and side == "SELL" and booked > 0 and cooldown_days:
        # A loss exit that partly filled before it ended: the shares sold at
        # a loss, so the cooldown applies as it would for a full fill (R2).
        trigger_cooldown(sstate, int(cooldown_days))
    elif side == "BUY" and booked > 0 and price:
        # Re-check R3: a BUY that partly filled and then ended (cancelled,
        # expired) left shares held with a trade booked but no position row,
        # entry price or entry date, so no stop-loss or hold rule knew them.
        # Track the filled part as the open position.
        sstate["entry_price"] = price
        sstate["entry_amount"] = booked * price
        sstate["entry_date"] = today_key_et()
        upsert_open_position(sym, price, today_key_et(), booked, booked * price,
                             strategy, estimated=False)
    details = (f"{side} order={order_id} status={o['status']} filled={filled} "
               f"booked={booked} reason={o.get('reject_reason')}")
    append_log(log_file, event, symbol=sym, side=side, order_id=order_id,
               status=o["status"], details=details)
    print_status(event, f"{sym} {details}")
    monitor.log_event(event, symbol=sym, metadata={
        "side": side, "order_id": order_id, "status": o["status"],
        "filled": filled, "strategy": strategy})
    monitor.log_error(f"order_{o['outcome']}", RuntimeError(details), symbol=sym,
                      severity="warning")


def confirm_sell(client: "PublicClient", result: Dict[str, Any], sym: str, qty: float,
                 strategy: str, log_file: str, sstate: Dict[str, Any],
                 entry_price: Optional[float] = None,
                 cooldown_days: Optional[int] = None) -> Optional[Dict[str, Any]]:
    """{"qty", "price"} when Public reports the SELL FILLED, else None (the
    caller must then book nothing as closed)."""
    if client.dry_run:
        return {"qty": qty, "price": None}
    order_id = str(result.get("orderId") or "")
    o = client.get_order_outcome(order_id)
    if o["outcome"] == "filled":
        _drop_presubmit(sstate, order_id)
        return {"qty": o["filled_quantity"], "price": o["average_price"]}
    _order_not_filled(o, order_id, sym, "SELL", qty, None, strategy, log_file,
                      sstate, entry_price, cooldown_days=cooldown_days)
    return None


def confirm_buy(client: "PublicClient", result: Dict[str, Any], sym: str,
                amount_usd: float, strategy: str, log_file: str,
                sstate: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """{"qty", "price"} when Public reports the BUY FILLED, else None."""
    if client.dry_run:
        return {"qty": None, "price": None}
    order_id = str(result.get("orderId") or "")
    o = client.get_order_outcome(order_id)
    if o["outcome"] == "filled":
        _drop_presubmit(sstate, order_id)
        return {"qty": o["filled_quantity"], "price": o["average_price"]}
    _order_not_filled(o, order_id, sym, "BUY", None, amount_usd, strategy, log_file,
                      sstate, None)
    return None


def reconcile_pending_orders(client: "PublicClient", state: Dict[str, Any],
                             log_file: str) -> int:
    """Resolve orders an earlier cycle left working. Returns how many are
    still working; their symbols are skipped by the exit and entry loops."""
    still = 0
    for sym, ss in list((state.get("symbols") or {}).items()):
        p = ss.get("pending_order") if isinstance(ss, dict) else None
        if not isinstance(p, dict) or not p.get("order_id"):
            continue
        if client.dry_run:
            ss.pop("pending_order", None)
            continue
        order_id = str(p["order_id"])
        side = str(p.get("side") or "SELL").upper()
        strategy = str(p.get("strategy") or "pending")
        o = client.get_order_outcome(order_id)
        filled = float(o["filled_quantity"] or 0.0)
        booked = float(p.get("filled_booked") or 0.0)
        price = o["average_price"]
        entry = p.get("entry_price")
        entry = float(entry) if entry else None
        new = filled - booked
        # Round 3d (reviewer P3): an order recorded before the POST (or a
        # working order) can outlive its booking when the end-of-run state
        # write failed or the run died after booking. If Public's order id
        # is already in bot_trades, the trade log and its P&L are not
        # written again; the ledger steps below are idempotent (closing a
        # closed row does nothing, a BUY rewrites the same quantity), except
        # lowering a row after a partial sale, which is left to a person.
        already = False
        if new > 1e-12 and booked <= 0:
            rec = league_status.trade_recorded(order_id)
            if rec is None:
                p["lookup_failures"] = int(p.get("lookup_failures") or 0) + 1
                append_log(log_file, "ORDER_BOOKING_UNKNOWN", symbol=sym, order_id=order_id,
                           details=f"{side} filled={filled}: trade log unreadable; kept pending")
                still += 1
                continue
            already = bool(rec)
            if already:
                append_log(log_file, "ORDER_ALREADY_BOOKED", symbol=sym, order_id=order_id,
                           details=f"{side} filled={filled}: found in the trade log; not booked again")
                print_status("ORDER_ALREADY_BOOKED", f"{sym} {side} {order_id}")
        if new > 1e-12 and not price:
            append_log(log_file, "ORDER_UNPRICED", symbol=sym, order_id=order_id,
                       details=f"{side} filled={filled} with no price; kept pending")
            still += 1
            continue
        if new > 1e-12:
            first_id = order_id if booked <= 0 else None
            if side == "SELL":
                if not already:
                    log_trade(symbol=sym, side="SELL", entry_price=entry, exit_price=price,
                              pnl_pct=((price - entry) / entry) if entry else None,
                              pnl_usd=((price - entry) * new) if entry else None,
                              amount_usd=new * price, strategy=strategy, order_id=first_id)
                if o["outcome"] != "filled":
                    if already:
                        _block_symbol(sym, f"partly filled SELL {order_id} was booked by an "
                                           f"earlier run that did not save; check the row")
                    else:
                        reduce_recorded_quantity(sym, ss, new)
            elif not already:
                log_trade(symbol=sym, side="BUY", entry_price=price, exit_price=None,
                          pnl_pct=None, pnl_usd=None, amount_usd=new * price,
                          strategy=strategy, order_id=first_id)
            p["filled_booked"] = filled
        if not o["terminal"]:
            p["lookup_failures"] = 0 if o.get("found") else int(p.get("lookup_failures") or 0) + 1
            append_log(log_file, "ORDER_STILL_PENDING", symbol=sym, order_id=order_id,
                       status=o["status"], details=f"{side} filled={filled}")
            why = _pending_stuck(p)
            if why:
                msg = (f"{side} {order_id} status={o['status']}: {why}. Not resubmitted; "
                       f"a person must check it at Public.")
                append_log(log_file, "ORDER_STUCK", symbol=sym, order_id=order_id, details=msg)
                print_status("ORDER_STUCK", f"{sym} {msg}")
                monitor.log_error("order_stuck", RuntimeError(msg), symbol=sym, severity="critical")
            else:
                monitor.log_error("order_still_pending",
                                  RuntimeError(f"{side} {order_id} status={o['status']} filled={filled}"),
                                  symbol=sym, severity="warning")
            still += 1
            continue
        ss.pop("pending_order", None)
        append_log(log_file, "ORDER_RESOLVED", symbol=sym, side=side, order_id=order_id,
                   status=o["status"], details=f"{side} filled={filled} price={price}")
        print_status("ORDER_RESOLVED", f"{sym} {side} {o['status']} filled={filled}")
        if side == "SELL" and filled > 0 and p.get("cooldown_days"):
            # Re-check R2: a loss exit that filled late still starts the
            # multi-day cooldown, exactly as an immediate fill does.
            trigger_cooldown(ss, int(p["cooldown_days"]))
        if side == "SELL" and o["outcome"] == "filled":
            pnl_pct = ((price - entry) / entry) if (entry and price) else None
            pnl_usd = ((price - entry) * filled) if (entry and price) else None
            close_position(sym, price or 0.0, pnl_pct, pnl_usd, strategy)
            for k in _ENTRY_STATE_KEYS:
                ss.pop(k, None)
            ss["halt_until_day_key_et"] = today_key_et()
        elif side == "BUY" and filled > 0 and price:
            ss["entry_price"] = price
            ss["entry_amount"] = filled * price
            ss["entry_date"] = today_key_et()
            upsert_open_position(sym, price, today_key_et(), filled, filled * price,
                                 strategy, estimated=False)
    return still


# -----------------------------
# Portfolio helpers
# -----------------------------
def get_market_regime() -> Optional[str]:
    """
    Returns 'bull', 'bear', or None if data unavailable.

    Uses dual SMA confirmation:
      - Bull: price above BOTH 20-day AND 50-day SMA
      - Bear: price below EITHER SMA

    The 20-day reacts faster (catches short-term selloffs like tariff events).
    The 50-day filters out noise and confirms the broader trend.
    Both must agree before calling bull — one disagreement = bear.
    """
    try:
        regime_symbol = os.getenv("REGIME_SYMBOL", "SPY")
        fast_period = int(os.getenv("REGIME_FAST", "20"))   # short-term filter
        slow_period = int(os.getenv("REGIME_SLOW", "50"))   # medium-term filter
        df = get_daily_bars(regime_symbol, slow_period + 10)
        if df is None or len(df) < slow_period:
            print_status("REGIME", f"insufficient data (got {len(df) if df is not None else 0} bars)")
            return None
        sma_fast = df["close"].rolling(fast_period).mean().iloc[-1]
        sma_slow = df["close"].rolling(slow_period).mean().iloc[-1]
        price = df["close"].iloc[-1]
        # Both SMAs must confirm bull — if either disagrees it's bear
        above_fast = price > sma_fast
        above_slow = price > sma_slow
        regime = "bull" if (above_fast and above_slow) else "bear"
        print_status("REGIME", f"price={price:.2f} sma{fast_period}={sma_fast:.2f} sma{slow_period}={sma_slow:.2f} above_fast={above_fast} above_slow={above_slow} -> {regime}")
        return regime
    except Exception as e:
        print_status("REGIME_ERROR", str(e))
        return None


def find_equity_position(portfolio: Dict[str, Any], symbol: str) -> Optional[Dict[str, Any]]:
    positions: list[Dict[str, Any]] = cast(list[Dict[str, Any]], portfolio.get("positions") or [])
    for p_typed in positions:
        inst: Dict[str, Any] = cast(Dict[str, Any], p_typed.get("instrument") or {})
        if inst.get("type") == "EQUITY" and str(inst.get("symbol") or "").upper() == symbol.upper():
            return p_typed
    return None


def count_open_positions(portfolio: Dict[str, Any], symbols: List[str]) -> int:
    return sum(1 for s in symbols if find_equity_position(portfolio, s))


def get_buying_power_usd(portfolio: Dict[str, Any]) -> float:
    bp: Dict[str, Any] = portfolio.get("buyingPower") or {}
    for key in ("cashOnlyBuyingPower", "buyingPower", "availableBuyingPower"):
        v = bp.get(key)
        if v is not None:
            try:
                return float(v)
            except Exception:
                pass
    return 0.0


def get_total_equity_usd(portfolio: Dict[str, Any]) -> float:
    total = 0.0
    equity_items: list[Dict[str, Any]] = cast(list[Dict[str, Any]], portfolio.get("equity") or [])
    for item_d in equity_items:
        try:
            total += float(item_d.get("value", 0.0) or 0.0)
        except Exception:
            pass
    return float(total)


def get_position_qty(pos: Dict[str, Any]) -> float:
    for key in ("quantity", "qty", "shares"):
        v = pos.get(key)
        if v is not None:
            try:
                return float(v)
            except Exception:
                pass
    return 0.0


def get_position_value_usd(pos: Dict[str, Any]) -> float:
    v = pos.get("currentValue")
    if v is not None:
        try:
            return float(v)
        except Exception:
            pass
    try:
        qty = float(pos.get("quantity", 0.0) or 0.0)
        lp2: Dict[str, Any] = pos.get("lastPrice") or {}
        px = float(lp2.get("lastPrice", 0.0) or 0.0)
        return qty * px
    except Exception:
        return 0.0


def get_unrealized_pnl_pct(pos: Dict[str, Any]) -> Optional[float]:
    ig: Dict[str, Any] = pos.get("instrumentGain") or {}
    gp: Optional[Any] = ig.get("gainPercentage")
    if gp is None:
        return None
    try:
        return float(gp) / 100.0
    except Exception:
        return None


def get_unrealized_pnl_usd(pos: Dict[str, Any]) -> Optional[float]:
    ig: Dict[str, Any] = pos.get("instrumentGain") or {}
    v: Optional[Any] = ig.get("gain")
    if v is None:
        return None
    try:
        return float(v)
    except Exception:
        return None


def get_last_price(pos: Dict[str, Any]) -> Optional[float]:
    # Try nested lastPrice.lastPrice first (Public portfolio format)
    lp: Dict[str, Any] = pos.get("lastPrice") or {}
    v: Optional[Any] = lp.get("lastPrice")
    if v is not None:
        try:
            return float(v)
        except Exception:
            pass
    # Try top-level price fields
    for key in ("lastPrice", "currentPrice", "price", "marketValue", "last", "mark"):
        val = pos.get(key)
        if val is not None and not isinstance(val, dict):
            try:
                return float(val)
            except Exception:
                pass
    # Fallback: derive from position value / quantity
    try:
        qty = get_position_qty(pos)
        val_usd = get_position_value_usd(pos)
        if qty and qty > 0 and val_usd and val_usd > 0:
            return round(val_usd / qty, 4)
    except Exception:
        pass
    return None


def get_avg_cost(pos: Dict[str, Any]) -> Optional[float]:
    for key in ("averageCost", "avgCost", "costBasis", "averagePrice"):
        v = pos.get(key)
        if v is not None:
            try:
                return float(v)
            except Exception:
                pass
    return None




# -----------------------------
# Confidence Score
# -----------------------------
def compute_confidence(
    momentum_score: float,
    trend_str: float,
    breakout_margin: float,
    regime: Optional[str],
) -> float:
    """
    Compute a 0.0–1.0 confidence score combining momentum, trend, and breakout signals.

    momentum_score:   raw momentum score (typically -0.05 to +0.05)
    trend_str:        trend_strength() output (0.0 to ~0.02)
    breakout_margin:  how far price cleared the breakout level as % of range (0.0 to 1.0+)
    regime:           "bull" / "bear" / None

    Returns:
        confidence in [0.0, 1.0]
        >= 0.7 → high  → full size
        0.4–0.7 → medium → 75% size
        < 0.4  → low   → 50% size
    """
    # Normalize each component to 0–1
    mom_norm = max(0.0, min(1.0, momentum_score / 0.05))      # 0.05 = strong momentum
    trend_norm = max(0.0, min(1.0, trend_str / 0.01))          # 0.01 = strong trend
    bo_norm = max(0.0, min(1.0, breakout_margin))               # already 0–1

    # Weighted combination
    raw = (mom_norm * 0.40) + (trend_norm * 0.30) + (bo_norm * 0.30)

    # Bear regime penalty
    if regime == "bear":
        raw *= 0.7

    return round(max(0.0, min(1.0, raw)), 4)


def confidence_size_factor(confidence: float) -> float:
    """Map confidence to position size multiplier."""
    if confidence >= 0.7:
        return 1.0    # full size
    elif confidence >= 0.4:
        return 0.75   # medium
    else:
        return 0.5    # low confidence — half size

# -----------------------------
# Trading Logic (LIVE)
# -----------------------------
def run_live_cycle(
    client: PublicClient,
    *,
    log_file: str,
    symbols: List[str],
    scan_symbols: List[str],
    max_trades_per_day: int,
    max_order_amount_usd: float,
    max_open_positions: int,
    atr_vol_threshold: float,
    take_profit_base: float,
    stop_loss_base: float,
    trend_strong_threshold: float,
    base_position_size: float,
    max_position_scale: float,
    withdraw_date: Optional[date],
    lockdown_days: int,
    max_exposure_early: float,
    max_exposure_mid: float,
    max_exposure_late: float,
    max_drawdown: float,
    daily_loss_limit: float,
    loss_cooldown_days: int,
    manage_all_positions: bool,
    atr_period: int,
    trend_fast: int,
    trend_slow: int,
    momentum_symbols: List[str],
    momentum_top_n: int = 3,
    momentum_sell_rank: int = 5,
    confidence_min_threshold: float = 0.3,
    breakout_lookback: int = 20,
    min_hold_days: int = 1,
) -> None:

    global _last_regime
    # Restore last regime from Supabase so GHA fresh runners don't spam "UNKNOWN → BULL"
    if _last_regime is None:
        _last_regime = _load_last_regime_from_supabase()
    regime = get_market_regime()
    print_status("MARKET_REGIME", str(regime))
    if regime != _last_regime:
        # Suppress UNKNOWN → X notifications (happens on fresh GHA runners)
        if _last_regime is not None:
            notify_regime_change(_last_regime, regime)
        _last_regime = regime

    # ── Momentum ranking (computed once per cycle) ───────────────────────────
    momentum_scores = rank_symbols(momentum_symbols)
    for ms in momentum_scores[:10]:
        if ms.valid:
            append_log(log_file, "MOMENTUM_SCORE", symbol=ms.symbol,
                details=f"rank={ms.rank} score={ms.score:.4f} r1d={ms.ret_1d:.4f} r5d={ms.ret_5d:.4f} r10d={ms.ret_10d:.4f}")
        print_status("MOMENTUM", f"{ms.symbol} rank={ms.rank} score={ms.score:.4f}")

    if os.path.exists(STOP_FILE):
        append_log(log_file, "STOPPED", details="STOP file detected")
        return

    # ── DAILY TRADE CAP — ENTRIES ONLY ─────────────────────────────────────
    #
    # FIXED 2026-08-08. This used to be:
    #
    #     trades_today = count_trades_today(log_file)   # BUYs *and* SELLs
    #     if trades_today >= max_trades_per_day:
    #         append_log(...); return
    #
    # ...which returned before the portfolio was even fetched. With
    # MAX_TRADES_PER_DAY=5 counting both sides, three entries plus two
    # stop-loss exits exhausted the cap — and every remaining open position
    # was then left completely unmanaged for the rest of the ET day. No
    # stop-loss, no take-profit, no DAILY_LOSS_LIMIT, no MAX_DRAWDOWN.
    #
    # The cap activates precisely on volatile days, which is exactly when
    # unmanaged positions are most dangerous. It is the same defect as the
    # MIN_HOLD bug: a CHURN control was silently governing RISK exits.
    #
    # Worse, the comment on the MIN_HOLD fix claimed this file already
    # mirrored league_core/risk.py's rule that CLOSE actions bypass the
    # daily cap. It did not. That was a description of a fix never applied
    # here — so the code asserted a safety property it did not have.
    #
    # Now: the cap governs ENTRIES only, and is enforced in the buy loop.
    # Exits always run.
    buys_today = count_buys_today(log_file)
    entries_blocked = buys_today >= max_trades_per_day
    if entries_blocked:
        append_log(log_file, "ENTRIES_CAPPED",
            details=(f"buys_today={buys_today} >= max={max_trades_per_day} — "
                     f"no new entries this cycle; ALL EXIT PATHS REMAIN ACTIVE"))
        print_status("ENTRIES_CAPPED", f"{buys_today}/{max_trades_per_day} — exits still active")

    # Retained for the per-order bookkeeping below (incremented on each fill).
    trades_today = count_trades_today(log_file)

    state = load_state()
    presubmit_hooks(client, state)  # round 3c: save each order before sending

    # Resolve orders an earlier cycle left working BEFORE reading the
    # portfolio, so fills since then are booked first (review F2).
    pending_left = reconcile_pending_orders(client, state, log_file)
    if pending_left:
        print_status("ORDERS_PENDING", f"{pending_left} order(s) still working; those symbols are skipped")

    portfolio = client.get_portfolio_v2()
    total_equity = get_total_equity_usd(portfolio)
    buying_power = get_buying_power_usd(portfolio)

    days_left = days_until_withdraw(withdraw_date)
    cap_total = compute_max_exposure(
        days_left,
        early=max_exposure_early,
        mid=max_exposure_mid,
        late=max_exposure_late,
        lockdown_days=lockdown_days,
    )

    # Full watchlist: SYMBOLS + SCAN_SYMBOLS, de-duped
    all_managed = list(dict.fromkeys(symbols + scan_symbols))

    # Build snapshots of currently held positions
    snapshots: list[dict[str, Any]] = []
    total_pos_value = 0.0
    snapshot_symbols = all_managed if manage_all_positions else symbols

    for sym in snapshot_symbols:
        pos = find_equity_position(portfolio, sym)
        if not pos:
            continue
        qty = get_position_qty(pos)
        if qty <= 0:
            continue
        pos_value = get_position_value_usd(pos)
        pnl_pct = get_unrealized_pnl_pct(pos)
        pnl_usd = get_unrealized_pnl_usd(pos)
        last_px = get_last_price(pos)
        avg_cost = get_avg_cost(pos)
        if last_px is None:
            print_status("PRICE_FALLBACK", f"{sym} last_px=None from portfolio — pos keys={list(pos.keys())[:8]}")

        # Exposure keeps counting the whole holding (unchanged, conservative).
        total_pos_value += float(pos_value)

        # Round 3: the bot manages and sells only the shares its own records
        # say it bought. No record: the holding is the owner's, never sold.
        # Records unreadable: nothing is sold this run, and a person is told.
        owned_status, owned_qty = bot_owned_quantity(sym, sym_state(state, sym))
        if owned_status == "unreadable":
            msg = (f"{sym}: the bot's position records could not be read, or a ledger "
                   f"write failed earlier (ledger_blocked={sym_state(state, sym).get('ledger_blocked')!r}), "
                   f"so it cannot tell its shares from the owner's. No exit this run.")
            append_log(log_file, "OWNED_QTY_UNREADABLE", symbol=sym, details=msg)
            print_status("OWNED_QTY_UNREADABLE", msg)
            monitor.log_error("owned_qty_unreadable", RuntimeError(msg), symbol=sym,
                              severity="critical")
            continue
        if owned_status == "none" and format_equity_quantity(qty) is None:
            # Leftover below Public's 5-decimal minimum (e.g. after a sale of
            # a 7-decimal holding): unsellable by anyone, so no alert.
            append_log(log_file, "DUST_HOLDING", symbol=sym, details=f"account={qty}; below 5 decimals")
            continue
        if owned_status == "none":
            msg = (f"{sym}: account holds {qty} but the bot has no record of buying "
                   f"it; treated as the owner's and never sold.")
            append_log(log_file, "UNTRACKED_HOLDING", symbol=sym, details=msg)
            print_status("UNTRACKED_HOLDING", msg)
            monitor.log_error("untracked_holding", RuntimeError(msg), symbol=sym,
                              severity="warning")
            continue
        account_qty = float(qty)
        if owned_qty < qty:
            frac = owned_qty / qty
            append_log(log_file, "MIXED_HOLDING", symbol=sym,
                       details=f"account={qty} bot_owned={owned_qty}; only the bot's part is managed")
            pos_value = float(pos_value) * frac
            pnl_usd = (pnl_usd * frac) if pnl_usd is not None else None
            qty = owned_qty

        snapshots.append({
            "symbol": sym,
            "pos": pos,
            "qty": float(qty),
            "account_qty": account_qty,
            "value": float(pos_value),
            "pnl_pct": pnl_pct,
            "pnl_usd": pnl_usd,
            "last": last_px,
            "avg_cost": avg_cost,
        })

    total_exposure = total_pos_value / total_equity if total_equity > 0 else 0.0

    notify_run_start(
        symbols=all_managed[:5],
        regime=regime,
        equity=total_equity,
        buying_power=buying_power,
    )

    append_log(
        log_file, "PORTFOLIO",
        details=(
            f"equity={total_equity:.2f} pos_value={total_pos_value:.2f} "
            f"exposure={total_exposure:.2%} bp={buying_power:.2f} "
            f"days_left={days_left} cap_total={cap_total:.2%} "
            f"open_positions={len(snapshots)}"
        ),
    )
    print_status(
        "PORTFOLIO",
        f"equity={total_equity:.2f} exposure={total_exposure:.2%} "
        f"cap={cap_total:.2%} positions={len(snapshots)}",
    )

    # ----------------------------------------------------------
    # Safety guard: empty portfolio while Supabase has open positions
    # ----------------------------------------------------------
    # If Public returned equity=0 / bp=0 / no snapshots but we have open
    # positions recorded in Supabase, the API is almost certainly pointed at
    # the wrong account (e.g. PUBLIC_ACCOUNT_ID missing when the token can
    # see multiple accounts). Without this guard the exit loop iterates an
    # empty list and silently skips TP/SL for every real holding.
    if total_equity == 0 and buying_power == 0 and not snapshots:
        ghost_opens: list[str] = []
        if supabase is not None:
            try:
                ghost_res = (
                    supabase.table("positions")
                    .select("symbol")
                    .eq("status", "open")
                    .execute()
                )
                ghost_opens = [
                    str(r.get("symbol") or "")
                    for r in (ghost_res.data or [])
                    if r.get("symbol")
                ]
            except Exception as _e:
                print_status("GHOST_CHECK_ERROR", str(_e))
        if ghost_opens:
            msg = (
                f"Public portfolio is empty (equity=0, bp=0, positions=0) "
                f"but Supabase has {len(ghost_opens)} open positions: "
                f"{','.join(sorted(set(ghost_opens))[:10])}. "
                f"Likely wrong account selected — set PUBLIC_ACCOUNT_ID. "
                f"Skipping cycle to avoid silently missing TP/SL."
            )
            append_log(log_file, "PORTFOLIO_EMPTY_ABORT", details=msg)
            print_status("PORTFOLIO_EMPTY_ABORT", msg)
            try:
                notify_error("run_live_cycle", msg, severity="critical")
            except Exception:
                pass
            return

    # ----------------------------------------------------------
    # Hard lockdown: sell everything we manage
    # ----------------------------------------------------------
    in_lockdown = days_left is not None and days_left <= lockdown_days
    if in_lockdown and snapshots:
        # Hardened 2026-08-08. Two problems here:
        #   1. The daily trade cap could `break` a liquidation partway
        #      through, leaving part of the book un-liquidated during a
        #      withdrawal lockdown. A lockdown is not churn — it must
        #      complete regardless of how many orders it takes.
        #   2. place_market_sell_quantity was unguarded, so ONE failure
        #      (halted symbol, transient 5xx) propagated out and abandoned
        #      every remaining symbol. Now failures are per-symbol.
        for snap in snapshots:
            sym = snap["symbol"]
            qty = snap["qty"]
            if sym_state(state, sym).get("pending_order"):
                append_log(log_file, "ORDER_STILL_PENDING", symbol=sym,
                    details="LOCKDOWN skipped: an earlier order is still working")
                continue
            try:
                result = client.place_market_sell_quantity(sym, qty)
            except Exception as lock_err:
                append_log(log_file, "ORDER_ERROR", symbol=sym,
                    details=f"LOCKDOWN sell failed: {lock_err}")
                monitor.log_error("place_sell_lockdown", lock_err, symbol=sym, severity="critical")
                print_status("ORDER_ERROR", f"{sym} LOCKDOWN sell failed — continuing")
                continue
            fill = confirm_sell(client, result, sym, qty, "lockdown", log_file,
                                sym_state(state, sym), entry_price=snap["avg_cost"])
            if fill is None:
                continue
            trades_today += 1
            monitor.trade_count += 1
            log_trade(
                symbol=sym, side="SELL",
                entry_price=snap["avg_cost"], exit_price=snap["last"],
                pnl_pct=snap["pnl_pct"], pnl_usd=snap["pnl_usd"],
                amount_usd=snap["value"], strategy="lockdown", order_id=str(result.get("orderId") or "") or None,
            )
            append_log(
                log_file, "LIVE_SELL_SUBMITTED",
                symbol=sym, side="SELL",
                amount_usd=f"{snap['value']:.2f}",
                order_id=result["orderId"],
                status="SUBMITTED" if not client.dry_run else "DRY_RUN",
                details=f"LOCKDOWN days_left={days_left} qty={qty:.8f}",
            )
            print_status("SELL_SUBMITTED", f"{sym} LOCKDOWN qty={qty:.8f}")
            # Book the close FIRST (round 3c, reviewer P2): the open row is the
            # bot's only ownership record, so a notification failure must not
            # leave it open (later runs would sell the owner's shares).
            # close_position never raises; a failed write blocks the symbol.
            close_position(sym, snap["last"], snap["pnl_pct"], snap["pnl_usd"], "lockdown")
            for _k in _ENTRY_STATE_KEYS:
                sym_state(state, sym).pop(_k, None)
            _notify_sell_safe(sym, snap["last"], snap["pnl_pct"], snap["pnl_usd"],
                              snap["value"], "lockdown")
        save_state(state)
        return

    # ----------------------------------------------------------
    # Per-symbol kill switches + TP/SL (EXIT LOGIC)
    # ----------------------------------------------------------
    for snap in snapshots:
        # NOTE: the `if trades_today >= max_trades_per_day: break` that used
        # to be here was removed 2026-08-08. It abandoned the exit loop
        # mid-book, so whichever symbols happened to sort later kept running
        # with no stop-loss and no kill switches. The cap now applies to
        # entries only — see the ENTRIES_CAPPED block in this function.
        sym = snap["symbol"]
        qty = snap["qty"]
        pnl_pct = snap["pnl_pct"]
        pnl_usd = snap["pnl_usd"]
        current_price = snap["last"]
        entry_price = snap["avg_cost"]
        pos_value = snap["value"]

        sstate = sym_state(state, sym)

        if sstate.get("pending_order"):
            # An earlier order for this symbol is still working at Public.
            # Placing another exit now could sell the same shares twice.
            append_log(log_file, "ORDER_STILL_PENDING", symbol=sym,
                       details="exits skipped this cycle: an earlier order is still working")
            continue

        # Round 3b (reviewer N3): dollar baselines follow the managed quantity.
        rescale_baselines(sstate, float(qty), _pos_finite(snap.get("account_qty")))

        # Roll day state at start of new trading day
        dkey = today_key_et()
        if sstate.get("day_key_et") != dkey:
            sstate["day_key_et"] = dkey
            sstate["day_start_value"] = float(pos_value)
            if float(sstate.get("peak_value") or 0.0) <= 0:
                sstate["peak_value"] = float(pos_value)
            if (sstate.get("halt_until_day_key_et") or "") < dkey:
                sstate["halt_until_day_key_et"] = ""

        # ── Halt / cooldown — ENTRY GATE ONLY ──────────────────────────────
        #
        # FIXED 2026-08-08. This used to `continue`, which skipped every exit
        # path for a symbol under halt: momentum exit, take-profit,
        # stop-loss, DAILY_LOSS_LIMIT and MAX_DRAWDOWN.
        #
        # Why that was dangerous: both flags are set IMMEDIATELY after
        # place_market_sell_quantity returns HTTP 200 — which means the order
        # was ACCEPTED, not FILLED. The fill is never verified. So if a
        # market SELL is accepted and then rejected, cancelled, or expires
        # unfilled (halted stock, near-close submission, fractional-share
        # edge case), the position survives — and was then blacklisted from
        # every exit path for up to LOSS_COOLDOWN_DAYS (deployed: 3).
        #
        # And note trigger_cooldown fires on the DYNAMIC_SL, DAILY_LOSS_LIMIT
        # and MAX_DRAWDOWN paths — so the blackout landed specifically on
        # positions that were already losing.
        #
        # Now it's computed, not obeyed, in the exit loop; the entry loop
        # still honours it (see should_halt_symbol check there).
        symbol_halted = should_halt_symbol(sstate)
        if symbol_halted:
            append_log(log_file, "HALTED_ENTRIES_ONLY", symbol=sym,
                       details=(f"cooldown={sstate.get('cooldown_until')} "
                                f"halt_day={sstate.get('halt_until_day_key_et')} — "
                                f"no new entries; ALL EXIT PATHS REMAIN ACTIVE"))
            print_status("HALTED", f"{sym} entries blocked — exits still active")

        # ── Authoritative entry lookup ──────────────────────────────────
        # Prefer the bot's own ledger (local sstate → Supabase positions row)
        # over Public.com's instrumentGain.gainPercentage. The API value uses
        # average cost basis across ALL lots — including any manual buys you
        # placed in the Public app — so it can disagree significantly with
        # what the bot actually paid. The bot only owns the orders it placed
        # itself; using its captured fill price gives deterministic TP/SL.
        bot_entry_price: Optional[float] = None
        try:
            _e = sstate.get("entry_price")
            if _e is not None:
                _ef = float(_e)
                if _ef > 0:
                    bot_entry_price = _ef
        except Exception:
            bot_entry_price = None
        entry_date_str = str(sstate.get("entry_date") or sstate.get("entry_day") or "")
        if bot_entry_price is None or not entry_date_str:
            _pos = get_open_position(sym)
            if _pos:
                if bot_entry_price is None:
                    try:
                        ep = _pos.get("entry_price")
                        if ep is not None:
                            epf = float(ep)
                            if epf > 0:
                                bot_entry_price = epf
                                sstate["entry_price"] = epf
                    except Exception:
                        pass
                if not entry_date_str:
                    ed = str(_pos.get("entry_date") or "")
                    if ed:
                        entry_date_str = ed
                        sstate["entry_date"] = ed

        # Override pnl_pct with bot's own basis if we have a real entry price.
        # API's avg-basis pnl is kept as `api_pnl_pct` for divergence logging.
        api_pnl_pct = pnl_pct  # what Public's portfolio v2 reported
        if bot_entry_price is not None and current_price is not None and float(current_price) > 0:
            new_pnl_pct = (float(current_price) - bot_entry_price) / bot_entry_price
            if api_pnl_pct is not None and abs(new_pnl_pct - api_pnl_pct) >= 0.005:
                append_log(log_file, "PNL_BASIS_DIFF", symbol=sym,
                    details=(
                        f"bot_entry={bot_entry_price:.4f} bot_pnl={new_pnl_pct:.2%} | "
                        f"api_avg_pnl={api_pnl_pct:.2%} | "
                        f"diff={(new_pnl_pct - api_pnl_pct):.2%} "
                        f"(bot uses bot_entry for TP/SL — api avg includes any manual lots)"
                    ))
            pnl_pct = new_pnl_pct
            # entry_price below is used for log fields — keep it bot-basis too.
            entry_price = bot_entry_price
            # pnl_usd is best-effort: pnl_pct * pos_value approximates dollar PnL,
            # accurate to the order of (1 + pnl_pct). Used for notifications only.
            pnl_usd = pnl_pct * float(pos_value or 0)

        # ── Minimum hold period ────────────────────────────────────────────
        #
        # FIXED 2026-08-08. This used to `continue`, skipping EVERY exit path
        # — momentum exit, take-profit, stop-loss, daily-loss kill switch and
        # max-drawdown kill switch — for the first `min_hold_days` days of a
        # position. With MIN_HOLD_DAYS=2 that meant the stop loss was
        # DISABLED for two days after every entry.
        #
        # The damage is visible in the trade history: realized losses averaged
        # -3.4% against a configured 2.5% stop, and three separate positions
        # exited at EXACTLY 2 days held (MSFT 06-09→06-11 -3.33%, META
        # 07-20→07-22 -2.92%, NVDA 07-22→07-24 -3.32%) — the stop had been
        # breached during the blackout and fired the moment it was allowed.
        # Worst case was TSLA at -6.02%, 2.4x the configured stop.
        #
        # Expectancy math on 18 closed trades (38.9% win rate, +4.0% avg win):
        #     realized  -3.4% avg loss -> -0.52% per trade
        #     enforced  -2.5% avg loss -> +0.03% per trade
        # The blackout is the difference between marginally positive and
        # reliably negative. The entry signal was never the problem.
        #
        # WHY THE HOLD EXISTS AT ALL: the original comment cites PDT. But PDT
        # (4+ day trades in 5 business days) applies to MARGIN accounts, and
        # portfolio v2 reports cashOnlyBuyingPower == buyingPower for this
        # account — it is a CASH account, where PDT does not apply. The real
        # cash-account constraint is settlement: proceeds are unsettled for
        # T+1, so RE-BUYING too quickly risks a good-faith violation. That is
        # a constraint on buying, not on selling.
        #
        # So: the hold now gates only the DISCRETIONARY exit (momentum fade).
        # Risk exits — stop loss, daily-loss limit, max drawdown — always run.
        # Mirrors the rule already in league_core/risk.py, where CLOSE actions
        # bypass the daily-trade cap so an emergency exit can never be blocked.
        min_hold_active = False
        if entry_date_str and min_hold_days > 0:
            try:
                entry_dt = datetime.strptime(entry_date_str, "%Y-%m-%d").date()
                days_held = (today_date_et() - entry_dt).days
                if days_held < min_hold_days:
                    min_hold_active = True
                    append_log(log_file, "MIN_HOLD_DISCRETIONARY_ONLY", symbol=sym,
                        details=f"held {days_held}d < {min_hold_days}d — momentum exit "
                                f"suppressed; stop-loss and kill switches STILL ACTIVE "
                                f"(entry={entry_date_str})")
                    print_status("MIN_HOLD", f"{sym} {days_held}d < {min_hold_days}d "
                                             f"— discretionary exits only")
            except Exception:
                pass

        # Momentum exit: sell if rank faded or score went negative (only for momentum symbols)
        # Don't momentum_exit at a loss — let stop loss handle it to avoid fee drag
        #
        # This is the DISCRETIONARY exit — the only one gated by min_hold. It
        # fires on a signal fading, not on risk, so deferring it a day or two
        # is acceptable. Stop-loss and the kill switches below are not gated.
        FEE_BUFFER = 0.005  # 0.5% minimum gain to cover fees before momentum exit
        if (not min_hold_active
                and sym in momentum_symbols
                and should_sell_momentum(sym, momentum_scores, momentum_sell_rank)
                and (pnl_pct is None or pnl_pct >= FEE_BUFFER)):
            try:
                result = client.place_market_sell_quantity(sym, qty)
            except Exception as sell_err:
                append_log(log_file, "ORDER_ERROR", symbol=sym, details=f"MOMENTUM_EXIT sell failed: {sell_err}")
                monitor.log_error("place_sell_momentum", sell_err, symbol=sym, severity="warning")
                continue
            fill = confirm_sell(client, result, sym, qty, "momentum_exit", log_file, sstate,
                                entry_price=entry_price)
            if fill is None:
                continue
            trades_today += 1
            monitor.trade_count += 1
            monitor.log_event("ORDER_FILLED", symbol=sym, metadata={"side": "SELL", "strategy": "momentum_exit"})
            # Fetch fill price FIRST, then compute PnL, then log — correct order
            sell_fill = fill["price"]
            # Get entry price: local state → Supabase positions → snapshot → 0
            _raw_entry = sstate.get("entry_price")
            if not _raw_entry or float(_raw_entry) <= 0:
                _pos = get_open_position(sym)
                if _pos:
                    _raw_entry = _pos.get("entry_price")
            true_entry = float(_raw_entry or entry_price or 0)
            true_amount = float(sstate.get("entry_amount") or pos_value or 0)
            actual_exit = sell_fill if sell_fill and sell_fill > 0 else float(current_price or 0)
            true_pnl_pct = ((actual_exit - true_entry) / true_entry) if true_entry > 0 else None
            true_pnl_usd = (true_pnl_pct * true_amount) if true_pnl_pct is not None else None
            sstate.pop("entry_price", None)
            sstate.pop("entry_amount", None)
            sstate.pop("entry_day", None)
            sstate.pop("entry_date", None)
            # Added 2026-08-08. peak_value/day_start_value are DOLLAR figures
            # tied to the position that just closed. Leaving them behind means
            # the next position in this symbol is measured against the old
            # position's high-water mark: close a $15 position (peak 15.4),
            # open a $9 one, and the day-roll computes dd = 1 - 9/15.4 = 41.6%
            # — far past MAX_DRAWDOWN=0.08. That fires an immediate, unintended
            # market sell of a brand-new healthy position, logs it as
            # `max_drawdown` so it looks like the risk system working, and
            # starts a 3-day cooldown. Allocations legitimately range ~$5.6-$15
            # here, so the >8% shrink needed to trigger it is easy to hit.
            sstate.pop("peak_value", None)
            sstate.pop("day_start_value", None)
            sstate.pop("baseline_qty", None)
            log_trade(
                symbol=sym, side="SELL",
                entry_price=true_entry if true_entry > 0 else None,
                exit_price=actual_exit,
                pnl_pct=true_pnl_pct, pnl_usd=true_pnl_usd,
                amount_usd=true_amount, strategy="momentum_exit", order_id=str(result.get("orderId") or "") or None,
            )
            append_log(
                log_file, "LIVE_SELL_SUBMITTED",
                symbol=sym, side="SELL",
                amount_usd=f"{true_amount:.2f}",
                order_id=result["orderId"],
                status="SUBMITTED" if not client.dry_run else "DRY_RUN",
                details=f"MOMENTUM_EXIT entry={true_entry or 0:.2f} exit={actual_exit:.2f} pnl={true_pnl_pct or 0:.2%} qty={qty:.8f} fill={sell_fill or 'N/A'}",
            )
            print_status("SELL_SUBMITTED", f"{sym} MOMENTUM_EXIT pnl={true_pnl_pct or 0:.2%} fill={actual_exit:.2f}")
            # Calculate estimated PnL for Discord if true values unavailable
            _disc_pnl_pct = true_pnl_pct
            _disc_pnl_usd = true_pnl_usd
            if _disc_pnl_pct is None and true_entry > 0:
                _disc_pnl_pct = (actual_exit - true_entry) / true_entry
                _disc_pnl_usd = _disc_pnl_pct * true_amount
            close_position(sym, actual_exit, true_pnl_pct, true_pnl_usd, "momentum_exit")
            _notify_sell_safe(sym, actual_exit, _disc_pnl_pct, _disc_pnl_usd, true_amount, "momentum_exit")
            sstate["halt_until_day_key_et"] = dkey
            continue

        # Update peak for drawdown tracking
        peak = max(float(sstate.get("peak_value") or 0.0), float(pos_value))
        sstate["peak_value"] = peak
        dd = (1.0 - float(pos_value) / peak) if peak > 0 else 0.0

        start_val = float(sstate.get("day_start_value") or float(pos_value) or 0.0)
        daily_ret = (float(pos_value) / start_val - 1.0) if start_val > 0 else 0.0

        append_log(
            log_file, "SYMBOL_STATE", symbol=sym,
            details=(
                f"value={pos_value:.2f} daily_ret={daily_ret:.2%} "
                f"dd={dd:.2%} peak={peak:.2f} start={start_val:.2f} "
                f"last={current_price or 'N/A'} avg_cost={entry_price or 'N/A'}"
            ),
        )

        # Kill switch: daily loss limit
        if daily_loss_limit > 0 and daily_ret <= -daily_loss_limit:
            try:
                result = client.place_market_sell_quantity(sym, qty)
            except Exception as sell_err:
                append_log(log_file, "ORDER_ERROR", symbol=sym, details=f"DAILY_LOSS_LIMIT sell failed: {sell_err}")
                monitor.log_error("place_sell_daily_loss", sell_err, symbol=sym, severity="warning")
                continue
            fill = confirm_sell(client, result, sym, qty, "daily_loss_limit", log_file, sstate,
                                entry_price=entry_price, cooldown_days=loss_cooldown_days)
            if fill is None:
                continue
            trades_today += 1
            monitor.trade_count += 1
            log_trade(
                symbol=sym, side="SELL",
                entry_price=entry_price, exit_price=current_price,
                pnl_pct=pnl_pct, pnl_usd=pnl_usd,
                amount_usd=pos_value, strategy="daily_loss_limit", order_id=str(result.get("orderId") or "") or None,
            )
            append_log(
                log_file, "LIVE_SELL_SUBMITTED",
                symbol=sym, side="SELL",
                amount_usd=f"{pos_value:.2f}",
                order_id=result["orderId"],
                status="SUBMITTED" if not client.dry_run else "DRY_RUN",
                details=f"DAILY_LOSS_LIMIT entry={entry_price or 0:.2f} exit={current_price or 0:.2f} daily_ret={daily_ret:.4%} qty={qty:.8f}",
            )
            print_status("SELL_SUBMITTED", f"{sym} DAILY_LOSS_LIMIT daily={daily_ret:.2%}")
            # Added 2026-08-08 — this branch and MAX_DRAWDOWN below were the
            # only two exits that skipped close_position()/notify_sell() and
            # left entry state behind. Three consequences, all silent:
            #   1. The Supabase position row stayed status='open' forever, and
            #      the entry loop then refused to ever re-buy that symbol
            #      ("Open Supabase position exists; skipping buy") — one kill
            #      switch fire permanently retired a ticker from the universe.
            #   2. Those phantom rows poison the empty-portfolio guard, which
            #      aborts the whole cycle (skipping TP/SL for EVERY symbol)
            #      when Public reports no positions but Supabase shows some.
            #   3. No Discord notice — the two most important exits in the
            #      system were the only ones that told you nothing.
            _kill_exit_price = float(fill["price"] or current_price or 0)
            try:
                close_position(sym, _kill_exit_price, pnl_pct, pnl_usd, "daily_loss_limit")
                _notify_sell_safe(sym, _kill_exit_price, pnl_pct, pnl_usd, pos_value, "daily_loss_limit")
            except Exception as _bk_err:
                append_log(log_file, "BOOKKEEPING_ERROR", symbol=sym,
                    details=f"DAILY_LOSS_LIMIT close_position failed: {_bk_err}")
            sstate.pop("entry_price", None)
            sstate.pop("entry_amount", None)
            sstate.pop("entry_day", None)
            sstate.pop("entry_date", None)
            sstate.pop("peak_value", None)
            sstate.pop("day_start_value", None)
            sstate.pop("baseline_qty", None)
            sstate["halt_until_day_key_et"] = dkey
            trigger_cooldown(sstate, loss_cooldown_days)
            continue

        # Kill switch: max drawdown
        if max_drawdown > 0 and dd >= max_drawdown:
            try:
                result = client.place_market_sell_quantity(sym, qty)
            except Exception as sell_err:
                append_log(log_file, "ORDER_ERROR", symbol=sym, details=f"MAX_DRAWDOWN sell failed: {sell_err}")
                monitor.log_error("place_sell_max_drawdown", sell_err, symbol=sym, severity="warning")
                continue
            fill = confirm_sell(client, result, sym, qty, "max_drawdown", log_file, sstate,
                                entry_price=entry_price, cooldown_days=loss_cooldown_days)
            if fill is None:
                continue
            trades_today += 1
            monitor.trade_count += 1
            log_trade(
                symbol=sym, side="SELL",
                entry_price=entry_price, exit_price=current_price,
                pnl_pct=pnl_pct, pnl_usd=pnl_usd,
                amount_usd=pos_value, strategy="max_drawdown", order_id=str(result.get("orderId") or "") or None,
            )
            append_log(
                log_file, "LIVE_SELL_SUBMITTED",
                symbol=sym, side="SELL",
                amount_usd=f"{pos_value:.2f}",
                order_id=result["orderId"],
                status="SUBMITTED" if not client.dry_run else "DRY_RUN",
                details=f"MAX_DRAWDOWN entry={entry_price or 0:.2f} exit={current_price or 0:.2f} dd={dd:.4%} qty={qty:.8f}",
            )
            print_status("SELL_SUBMITTED", f"{sym} MAX_DRAWDOWN dd={dd:.2%}")
            # See the DAILY_LOSS_LIMIT branch above for why this bookkeeping
            # is here (added 2026-08-08).
            _kill_exit_price = float(fill["price"] or current_price or 0)
            try:
                close_position(sym, _kill_exit_price, pnl_pct, pnl_usd, "max_drawdown")
                _notify_sell_safe(sym, _kill_exit_price, pnl_pct, pnl_usd, pos_value, "max_drawdown")
            except Exception as _bk_err:
                append_log(log_file, "BOOKKEEPING_ERROR", symbol=sym,
                    details=f"MAX_DRAWDOWN close_position failed: {_bk_err}")
            sstate.pop("entry_price", None)
            sstate.pop("entry_amount", None)
            sstate.pop("entry_day", None)
            sstate.pop("entry_date", None)
            sstate.pop("peak_value", None)
            sstate.pop("day_start_value", None)
            sstate.pop("baseline_qty", None)
            sstate["halt_until_day_key_et"] = dkey
            trigger_cooldown(sstate, loss_cooldown_days)
            continue

        # Dynamic TP / SL
        # If Public API doesn't return gainPercentage, calculate from stored entry_price
        # Fall back to Supabase positions table if not in local state (survives runner restarts)
        if pnl_pct is None:
            stored_entry = sstate.get("entry_price")
            entry_source = "sstate"
            if not stored_entry:
                pos_record = get_open_position(sym)
                if pos_record:
                    stored_entry = pos_record.get("entry_price")
                    entry_source = "supabase_positions"
                    if stored_entry:
                        sstate["entry_price"] = float(stored_entry)
                        sstate["entry_date"] = str(pos_record.get("entry_date") or "")
            if stored_entry and current_price and float(stored_entry) > 0:
                pnl_pct = (float(current_price) - float(stored_entry)) / float(stored_entry)
                append_log(log_file, "SYMBOL_STATE", symbol=sym,
                    details=f"pnl_pct from entry_price ({entry_source}): entry={float(stored_entry):.2f} last={current_price:.2f} pnl={pnl_pct:.2%}")
            else:
                # Previously a silent `continue` — every TP/SL was skipped without
                # explanation. Make this loud so we can see in the dashboard exactly
                # which positions are missing entry data and why.
                append_log(log_file, "SKIP", symbol=sym,
                    details=(
                        f"TP/SL skipped: pnl_pct unavailable "
                        f"(api_gain_pct=None, sstate_entry={sstate.get('entry_price')}, "
                        f"supabase_entry={stored_entry}, last_price={current_price})"
                    ))
                print_status("SKIP", f"{sym} TP/SL no pnl_pct, no entry_price found")
                continue

        # ── STOP LOSS IS NOT BAR-DEPENDENT — COMPUTE IT FIRST ──────────────
        #
        # RESTRUCTURED 2026-08-08. This block used to fetch daily bars and
        # then `continue` on two conditions BEFORE reaching either the
        # take-profit or the stop-loss comparison below:
        #
        #   1. insufficient bars   -> continue
        #   2. atr/price < ATR_VOL_THRESHOLD (0.01) -> continue
        #
        # Both skipped the stop loss, and both were wrong to.
        #
        # (1) is a DATA failure. get_daily_bars returns None on any Polygon
        #     outage, rate-limit or bad symbol. So a data-provider blip
        #     disabled the stop loss for EVERY position simultaneously —
        #     exits failing open on exactly the input we cannot trust.
        #
        # (2) is worse because it is PERMANENT. ATR_VOL_THRESHOLD is an
        #     ENTRY-quality filter meaning "don't trade dead tape"; it was
        #     copy-pasted into the exit path. SGOV sits near 0.05% ATR;
        #     SCHD/SCHB/VTI run 0.6-0.9%. Every one of those is below the
        #     1% threshold essentially always, so positions in the four
        #     lowest-volatility names in STOCK_SYMBOLS had NO STOP LOSS AT
        #     ALL, ever. SPY and QQQ lost theirs whenever tape went quiet.
        #
        # Note also that calculate_atr returns NaN on thin data, and
        # `not NaN` is False while `NaN < 0.01` is also False — so a NaN ATR
        # silently PASSED this gate. The gate's behaviour under bad data was
        # not even self-consistent.
        #
        # The key realisation: dynamic_sl never needed the bars. It is
        # stop_loss_base scaled by regime, both already in scope. Only the
        # SCALED take-profit needs `strength`, which needs bars. So the stop
        # is computed unconditionally, and a bar failure now degrades to
        # "no take-profit this cycle" rather than "no risk control at all".
        #
        # Same principle as the MIN_HOLD fix above and league_core/risk.py:
        # nothing may stand between a risk condition and the order that
        # resolves it.
        dynamic_sl = stop_loss_base * (0.8 if regime == "bear" else 1.0)

        # ── Everything below is for the SCALED TAKE-PROFIT only ────────────
        #
        # All four are reset PER SYMBOL. `strength` and `scale` were added to
        # this reset on 2026-09-11: they are assigned only inside the `else`
        # branch below, so on a symbol where TP scaling is unavailable they
        # previously retained the PREVIOUS symbol's values and were logged as
        # if they belonged to this one. On the first such symbol in a fresh
        # process they were undefined entirely, raising NameError out of the
        # cycle. Same class of fault as the None formatting below.
        tp_available = False
        fee_adjusted_tp = None
        strength = None
        scale = None

        df = get_daily_bars(sym)
        if df is None or len(df) < trend_slow + 5:
            append_log(log_file, "TP_SCALING_UNAVAILABLE", symbol=sym,
                details=(f"insufficient bars (got {len(df) if df is not None else 0}, "
                         f"need {trend_slow + 5}) — take-profit skipped this cycle; "
                         f"STOP LOSS STILL ACTIVE at {dynamic_sl:.2%}"))
            print_status("SKIP", f"{sym} TP unavailable (bars) — SL active")
        else:
            atr = calculate_atr(df, atr_period)
            price = float(df["close"].iloc[-1])
            atr_ok = bool(price) and bool(atr) and (atr == atr) and (atr / price >= atr_vol_threshold)
            if not atr_ok:
                atr_pct = (atr / price) if (atr and price and atr == atr) else 0.0
                append_log(log_file, "TP_SCALING_UNAVAILABLE", symbol=sym,
                    details=(f"ATR gate (price={price}, atr={atr}, "
                             f"atr/price={atr_pct:.4%} < {atr_vol_threshold:.2%}) — "
                             f"take-profit skipped; STOP LOSS STILL ACTIVE at {dynamic_sl:.2%}"))
                print_status("SKIP", f"{sym} TP unavailable (ATR) — SL active")
            else:
                strength = trend_strength(df, trend_fast, trend_slow)
                # Scale TP based on trend strength (from risk.py dynamic_take_profit)
                scale = min(1 + (strength / trend_strong_threshold), max_position_scale)
                dynamic_tp = take_profit_base * (1 + 0.5 * min(scale - 1, 1.5))
                # Add fee buffer so we only TP if gain meaningfully exceeds fees
                fee_adjusted_tp = dynamic_tp + 0.003  # ~0.3% fee buffer per round trip
                tp_available = True

        if tp_available and pnl_pct >= fee_adjusted_tp:
            try:
                result = client.place_market_sell_quantity(sym, qty)
            except Exception as sell_err:
                append_log(log_file, "ORDER_ERROR", symbol=sym, details=f"DYNAMIC_TP sell failed: {sell_err}")
                monitor.log_error("place_sell_tp", sell_err, symbol=sym, severity="warning")
                continue
            fill = confirm_sell(client, result, sym, qty, "dynamic_tp", log_file, sstate,
                                entry_price=entry_price)
            if fill is None:
                continue
            trades_today += 1
            monitor.trade_count += 1
            # Use stored entry price for accurate PnL if available
            # Fetch fill price FIRST, then compute PnL, then log — correct order
            sell_fill = fill["price"]
            _raw_entry = sstate.get("entry_price")
            if not _raw_entry or float(_raw_entry) <= 0:
                _pos = get_open_position(sym)
                if _pos:
                    _raw_entry = _pos.get("entry_price")
            true_entry = float(_raw_entry or entry_price or 0)
            true_amount = float(sstate.get("entry_amount") or pos_value or 0)
            actual_exit = sell_fill if sell_fill and sell_fill > 0 else float(current_price or 0)
            true_pnl_pct = ((actual_exit - true_entry) / true_entry) if true_entry > 0 else None
            true_pnl_usd = (true_pnl_pct * true_amount) if true_pnl_pct is not None else None
            sstate.pop("entry_price", None)
            sstate.pop("entry_amount", None)
            sstate.pop("entry_day", None)
            sstate.pop("entry_date", None)
            # Added 2026-08-08. peak_value/day_start_value are DOLLAR figures
            # tied to the position that just closed. Leaving them behind means
            # the next position in this symbol is measured against the old
            # position's high-water mark: close a $15 position (peak 15.4),
            # open a $9 one, and the day-roll computes dd = 1 - 9/15.4 = 41.6%
            # — far past MAX_DRAWDOWN=0.08. That fires an immediate, unintended
            # market sell of a brand-new healthy position, logs it as
            # `max_drawdown` so it looks like the risk system working, and
            # starts a 3-day cooldown. Allocations legitimately range ~$5.6-$15
            # here, so the >8% shrink needed to trigger it is easy to hit.
            sstate.pop("peak_value", None)
            sstate.pop("day_start_value", None)
            sstate.pop("baseline_qty", None)
            log_trade(
                symbol=sym, side="SELL",
                entry_price=true_entry if true_entry > 0 else None,
                exit_price=actual_exit,
                pnl_pct=true_pnl_pct, pnl_usd=true_pnl_usd,
                amount_usd=true_amount, strategy="dynamic_tp", order_id=str(result.get("orderId") or "") or None,
            )
            append_log(
                log_file, "LIVE_SELL_SUBMITTED",
                symbol=sym, side="SELL",
                amount_usd=f"{true_amount:.2f}",
                order_id=result["orderId"],
                status="SUBMITTED" if not client.dry_run else "DRY_RUN",
                details=f"DYNAMIC_TP entry={true_entry or 0:.2f} exit={actual_exit:.2f} pnl={true_pnl_pct or 0:.2%} tp={fee_adjusted_tp:.2%} fill={sell_fill or 'N/A'}",
            )
            print_status("SELL_SUBMITTED", f"{sym} DYNAMIC_TP pnl={true_pnl_pct or 0:.2%} fill={actual_exit:.2f}")
            _disc_pnl_pct = true_pnl_pct
            _disc_pnl_usd = true_pnl_usd
            if _disc_pnl_pct is None and true_entry > 0:
                _disc_pnl_pct = (actual_exit - true_entry) / true_entry
                _disc_pnl_usd = _disc_pnl_pct * true_amount
            close_position(sym, actual_exit, true_pnl_pct, true_pnl_usd, "dynamic_tp")
            _notify_sell_safe(sym, actual_exit, _disc_pnl_pct, _disc_pnl_usd, true_amount, "dynamic_tp")
            sstate["halt_until_day_key_et"] = dkey

        elif pnl_pct <= -dynamic_sl:
            try:
                result = client.place_market_sell_quantity(sym, qty)
            except Exception as sell_err:
                append_log(log_file, "ORDER_ERROR", symbol=sym, details=f"DYNAMIC_SL sell failed: {sell_err}")
                monitor.log_error("place_sell_sl", sell_err, symbol=sym, severity="warning")
                continue
            fill = confirm_sell(client, result, sym, qty, "dynamic_sl", log_file, sstate,
                                entry_price=entry_price, cooldown_days=loss_cooldown_days)
            if fill is None:
                continue
            trades_today += 1
            monitor.trade_count += 1
            # Fetch fill price FIRST, then compute PnL, then log — correct order
            sell_fill = fill["price"]
            _raw_entry = sstate.get("entry_price")
            if not _raw_entry or float(_raw_entry) <= 0:
                _pos = get_open_position(sym)
                if _pos:
                    _raw_entry = _pos.get("entry_price")
            true_entry = float(_raw_entry or entry_price or 0)
            true_amount = float(sstate.get("entry_amount") or pos_value or 0)
            actual_exit = sell_fill if sell_fill and sell_fill > 0 else float(current_price or 0)
            true_pnl_pct = ((actual_exit - true_entry) / true_entry) if true_entry > 0 else None
            true_pnl_usd = (true_pnl_pct * true_amount) if true_pnl_pct is not None else None
            sstate.pop("entry_price", None)
            sstate.pop("entry_amount", None)
            sstate.pop("entry_day", None)
            sstate.pop("entry_date", None)
            # Added 2026-08-08. peak_value/day_start_value are DOLLAR figures
            # tied to the position that just closed. Leaving them behind means
            # the next position in this symbol is measured against the old
            # position's high-water mark: close a $15 position (peak 15.4),
            # open a $9 one, and the day-roll computes dd = 1 - 9/15.4 = 41.6%
            # — far past MAX_DRAWDOWN=0.08. That fires an immediate, unintended
            # market sell of a brand-new healthy position, logs it as
            # `max_drawdown` so it looks like the risk system working, and
            # starts a 3-day cooldown. Allocations legitimately range ~$5.6-$15
            # here, so the >8% shrink needed to trigger it is easy to hit.
            sstate.pop("peak_value", None)
            sstate.pop("day_start_value", None)
            sstate.pop("baseline_qty", None)
            log_trade(
                symbol=sym, side="SELL",
                entry_price=true_entry if true_entry > 0 else None,
                exit_price=actual_exit,
                pnl_pct=true_pnl_pct, pnl_usd=true_pnl_usd,
                amount_usd=true_amount, strategy="dynamic_sl", order_id=str(result.get("orderId") or "") or None,
            )
            append_log(
                log_file, "LIVE_SELL_SUBMITTED",
                symbol=sym, side="SELL",
                amount_usd=f"{true_amount:.2f}",
                order_id=result["orderId"],
                status="SUBMITTED" if not client.dry_run else "DRY_RUN",
                details=f"DYNAMIC_SL entry={true_entry or 0:.2f} exit={actual_exit:.2f} pnl={true_pnl_pct or 0:.2%} sl={dynamic_sl:.2%} fill={sell_fill or 'N/A'}",
            )
            print_status("SELL_SUBMITTED", f"{sym} DYNAMIC_SL pnl={true_pnl_pct or 0:.2%} fill={actual_exit:.2f}")
            _disc_pnl_pct = true_pnl_pct
            _disc_pnl_usd = true_pnl_usd
            if _disc_pnl_pct is None and true_entry > 0:
                _disc_pnl_pct = (actual_exit - true_entry) / true_entry
                _disc_pnl_usd = _disc_pnl_pct * true_amount
            close_position(sym, actual_exit, true_pnl_pct, true_pnl_usd, "dynamic_sl")
            _notify_sell_safe(sym, actual_exit, _disc_pnl_pct, _disc_pnl_usd, true_amount, "dynamic_sl")
            sstate["halt_until_day_key_et"] = dkey
            trigger_cooldown(sstate, loss_cooldown_days)

        else:
            # Position is held but neither TP nor SL triggered. Log the decision
            # so the dashboard shows *why* we didn't sell (instead of just nothing).
            #
            # FIXED 2026-09-11. This line previously used bare
            # `{fee_adjusted_tp:.2%}`, `{strength:.4f}` and `{scale:.2f}`.
            # After the 2026-08-08 ATR restructure, all three can legitimately
            # be None/stale when take-profit scaling is unavailable, and the
            # None case raised TypeError out of the whole cycle — skipping
            # every remaining stop-loss check and the entire entry loop.
            #
            # Every value below now goes through a None-safe helper, so this
            # statement cannot raise regardless of what the cycle computed.
            # When TP scaling is off you get `tp=N/A strength=N/A scale=N/A`,
            # which is the honest reading: those quantities were never
            # calculated this cycle.
            append_log(log_file, "TP_SL_HOLD", symbol=sym,
                details=(
                    f"pnl={fmt_pct(pnl_pct)} between -sl={fmt_pct(-dynamic_sl if dynamic_sl is not None else None)} "
                    f"and tp={fmt_pct(fee_adjusted_tp)} "
                    f"(strength={fmt_float(strength)} scale={fmt_money(scale)})"
                ))

    # ----------------------------------------------------------
    # ENTRY LOGIC
    # ----------------------------------------------------------
    open_positions = count_open_positions(portfolio, all_managed)
    _exp_str = f"{total_exposure:.2%}"
    _cap_str = f"{cap_total:.2%}"
    _bp_str  = f"{buying_power:.2f}"
    append_log(log_file, "ENTRY_SCAN", details=f"trades_today={trades_today} regime={regime} exposure={_exp_str} cap={_cap_str} bp={_bp_str} open={open_positions}/{max_open_positions}")

    # Keep a $25 buffer to avoid margin calls (maintenance requirement cushion)
    MARGIN_BUFFER = 25.0
    safe_buying_power = buying_power - MARGIN_BUFFER

    if (
        trades_today < max_trades_per_day
        and total_exposure < cap_total
        and safe_buying_power > 5.0   # >= Public's $5 fractional minimum
        and open_positions < max_open_positions
    ):
        # Buy candidates: union of momentum_symbols and all_managed, ranked by momentum
        buy_universe = list(dict.fromkeys(momentum_symbols + all_managed))
        for sym in buy_universe:
            # The daily cap lives HERE and only here — it governs entries.
            # `entries_blocked` is the pre-cycle verdict; `buys_today` is
            # incremented below as we fill, so a single cycle can't blow
            # through the cap either.
            if entries_blocked or buys_today >= max_trades_per_day:
                break
            if open_positions >= max_open_positions:
                break

            # Skip if already holding (live portfolio is the source of truth)
            if find_equity_position(portfolio, sym):
                continue

            # Skip while an earlier order for this symbol is still working.
            if (state.get("symbols") or {}).get(sym, {}).get("pending_order"):
                continue

            # Belt-and-suspenders: also check Supabase. If a recent buy hasn't
            # surfaced in the portfolio mirror yet (very rare for market orders
            # but possible across short cron cadences), this prevents a duplicate.
            existing_open = get_open_position(sym)
            if existing_open:
                append_log(log_file, "SKIP", symbol=sym,
                    details=f"Open Supabase position exists (entry={existing_open.get('entry_date')}); skipping buy")
                continue

            # Skip if in cooldown
            sstate = sym_state(state, sym)
            if should_halt_symbol(sstate):
                append_log(log_file, "SKIP", symbol=sym, details="In cooldown, skipping buy")
                continue

            # ── Signal check: momentum OR breakout ───────────────────
            mom_score = next((ms for ms in momentum_scores if ms.symbol == sym), None)
            mom_score_val = mom_score.score if (mom_score and mom_score.valid) else -999.0

            # Momentum buys require bull regime
            momentum_signal = (
                regime == "bull"
                and mom_score is not None
                and mom_score.valid
                and mom_score.score > 0
                and mom_score.rank <= momentum_top_n
            )

            # Only run breakout check if momentum didn't already qualify
            breakout_result = None
            breakout_signal = False
            breakout_size_factor = 1.0
            if not momentum_signal and sym in momentum_symbols:
                breakout_result = check_breakout(
                    sym, regime,
                    momentum_score=mom_score_val,
                    lookback=breakout_lookback,
                )
                breakout_signal = breakout_result.signal
                breakout_size_factor = breakout_result.size_factor
                append_log(log_file, "BREAKOUT_CHECK", symbol=sym,
                    details=f"signal={breakout_result.signal} reason={breakout_result.reason} "
                            f"price={breakout_result.price} threshold={breakout_result.threshold} "
                            f"regime={regime} size_factor={breakout_result.size_factor}")

            if not momentum_signal and not breakout_signal:
                reason = "no momentum or breakout signal"
                if mom_score and mom_score.valid:
                    reason = f"momentum rank={mom_score.rank} score={mom_score.score:.4f}, no breakout"
                append_log(log_file, "SKIP", symbol=sym, details=reason)
                # ── Phase 1 observer (added 2026-09-11) ───────────────────
                # Records the candidate we just declined, so we can later
                # measure whether declining it was right. Read-only: returns
                # None, never raises, and is a no-op unless
                # MISSED_OPP_TRACKING is explicitly enabled.
                #
                # Placement is deliberate — AFTER the decision and the
                # existing SKIP log, immediately BEFORE the unchanged
                # `continue`. It observes an outcome that is already final;
                # it cannot influence one. The condition above, the reason
                # string, and the `continue` below are all untouched.
                record_skipped_candidate(
                    sym, reason,
                    # ADDED 2026-09-22. `price` was always null in
                    # bot_missed_opportunities even when a real price was
                    # known, because this call site never passed it — every
                    # layer below (hook signature, pass-through, _to_float
                    # insert) already supported it.
                    #
                    # The Phase 1 note claimed price was unavailable here
                    # because get_daily_bars runs AFTER the skip. True on
                    # the momentum path, WRONG on the breakout path:
                    # check_breakout has already run by this point and
                    # breakout_result.price is in scope — the BREAKOUT_CHECK
                    # log three statements above formats that exact value,
                    # which is why it kept showing up inside
                    # indicators.breakout_reason while the price column
                    # stayed empty.
                    #
                    # Reads a value already computed. NO new market-data
                    # fetch is added to this loop. Stays None when the
                    # breakout check did not run (symbols outside
                    # MOMENTUM_SYMBOLS) — an honest null beats a price from
                    # the wrong source.
                    price=(breakout_result.price if breakout_result is not None else None),
                    score=(mom_score.score if (mom_score and mom_score.valid) else None),
                    rank=(mom_score.rank if (mom_score and mom_score.valid) else None),
                    regime=regime,
                    signal_type=("momentum" if (mom_score and mom_score.valid) else None),
                    run_id=getattr(monitor, "run_id", None),
                    indicators={
                        "momentum_top_n":   momentum_top_n,
                        "breakout_checked": breakout_result is not None,
                        "breakout_reason":  (breakout_result.reason
                                             if breakout_result is not None else None),
                    },
                )
                continue

            signal_type = "momentum" if momentum_signal else "breakout"

            df = get_daily_bars(sym)
            if df is None or len(df) < trend_slow + 5:
                append_log(log_file, "SKIP", symbol=sym, details=f"no price data or insufficient bars (got {len(df) if df is not None else 0})")
                continue

            atr = calculate_atr(df, atr_period)
            price = float(df["close"].iloc[-1])

            if price <= 0 or not atr:
                append_log(log_file, "SKIP", symbol=sym, details="invalid price or ATR")
                continue

            if atr / price < atr_vol_threshold:
                append_log(log_file, "SKIP", symbol=sym, details="ATR below volatility threshold")
                continue

            strength = trend_strength(df, trend_fast, trend_slow)

            remaining_exposure = cap_total - total_exposure
            if remaining_exposure <= 0:
                break

            # ── Confidence score ──────────────────────────────────────────
            bo_margin = 0.0
            if breakout_result is not None and breakout_result.range_size and breakout_result.range_size > 0:
                bo_margin = max(0.0, (price - (breakout_result.recent_high or price)) / breakout_result.range_size)

            confidence = compute_confidence(
                momentum_score=mom_score_val,
                trend_str=strength,
                breakout_margin=bo_margin,
                regime=regime,
            )
            conf_factor = confidence_size_factor(confidence)

            if confidence < confidence_min_threshold:
                append_log(log_file, "SKIP", symbol=sym,
                    details=f"confidence={confidence:.4f} below min={confidence_min_threshold:.2f}")
                continue

            # Position sizing: base * scale * confidence factor
            scale = min(1 + (strength / trend_strong_threshold), max_position_scale)
            raw_alloc = min(
                total_equity * base_position_size * scale,
                max_order_amount_usd,
                total_equity * remaining_exposure,
                safe_buying_power * 0.95,
            )
            alloc_value = raw_alloc * conf_factor * breakout_size_factor

            # Public's fractional-share minimum is $5.00. The old floor here
            # was $1.00, which let sub-minimum orders through to be rejected
            # by the broker: MAX_ORDER_AMOUNT_USD=15 x conf_factor 0.75 x
            # breakout_size_factor 0.5 = $5.625, and equity-constrained
            # paths went lower still. That is the $5.625 order observed on
            # the MSFT entry. Round up to the minimum when the budget allows
            # it, otherwise skip and say why.
            MIN_FRACTIONAL_USD = 5.0
            if alloc_value < MIN_FRACTIONAL_USD:
                if raw_alloc >= MIN_FRACTIONAL_USD:
                    append_log(log_file, "SIZE_ROUNDED_UP", symbol=sym,
                        details=(f"alloc ${alloc_value:.2f} < ${MIN_FRACTIONAL_USD:.2f} "
                                 f"broker minimum; rounding up (raw=${raw_alloc:.2f})"))
                    alloc_value = MIN_FRACTIONAL_USD
                else:
                    append_log(log_file, "SKIP", symbol=sym,
                        details=(f"alloc ${alloc_value:.2f} and budget ${raw_alloc:.2f} "
                                 f"both below ${MIN_FRACTIONAL_USD:.2f} broker minimum"))
                    continue

            qty = alloc_value / price
            if qty <= 0:
                continue

            try:
                result = client.place_market_buy_amount(sym, alloc_value)
            except Exception as order_err:
                append_log(log_file, "ORDER_ERROR", symbol=sym,
                    details=f"BUY failed: {order_err} qty={qty:.8f} alloc={alloc_value:.2f} price={price:.4f}")
                monitor.log_error("place_buy", order_err, symbol=sym, severity="warning")
                continue
            trades_today += 1
            buys_today += 1          # governs the entry cap — see loop head
            open_positions += 1
            total_pos_value += alloc_value
            total_exposure = total_pos_value / total_equity

            sstate = sym_state(state, sym)
            # Book only what Public reports FILLED (review F2). A submitted
            # but unfilled BUY still counts against today's entry cap.
            fill = confirm_buy(client, result, sym, alloc_value, signal_type, log_file, sstate)
            if fill is None:
                append_log(
                    log_file, "LIVE_BUY_SUBMITTED",
                    symbol=sym, side="BUY", amount_usd=f"{alloc_value:.2f}",
                    order_id=result["orderId"], status="NOT_FILLED",
                    details=f"signal={signal_type} not filled at submission check",
                )
                continue
            monitor.trade_count += 1
            if fill["qty"]:
                # Round 3d: the ledger quantity is what Public filled, never
                # an estimate from dollars / price (a fill reported without
                # an average price used to keep the estimate).
                qty = float(fill["qty"])
                if fill["price"]:
                    alloc_value = qty * float(fill["price"])

            # Store entry price and date in state for accurate PnL tracking and hold period
            sstate["entry_price"] = price
            sstate["entry_amount"] = alloc_value
            sstate["entry_date"] = today_key_et()

            # Public's average fill price (more accurate than Polygon close)
            fill_price = fill["price"]
            actual_entry = fill_price if fill_price and fill_price > 0 else price
            entry_is_estimated = fill_price is None or fill_price <= 0

            log_trade(
                symbol=sym, side="BUY",
                entry_price=actual_entry, exit_price=None,
                pnl_pct=None, pnl_usd=None,
                amount_usd=alloc_value, strategy=signal_type,
                order_id=str(result.get("orderId") or "") or None,
            )
            append_log(
                log_file, "LIVE_BUY_SUBMITTED",
                symbol=sym, side="BUY",
                amount_usd=f"{alloc_value:.2f}",
                order_id=result["orderId"],
                status="SUBMITTED" if not client.dry_run else "DRY_RUN",
                details=f"signal={signal_type} confidence={confidence:.4f} conf_factor={conf_factor:.2f} strength={strength:.4f} scale={scale:.2f} alloc={alloc_value:.2f} price={actual_entry:.4f} fill={fill_price or 'N/A'}",
            )
            # Store actual fill price in state for accurate exit PnL
            sstate["entry_price"] = actual_entry
            print_status("BUY_SUBMITTED", f"{sym} alloc=${alloc_value:.2f} confidence={confidence:.4f} signal={signal_type} fill={actual_entry:.2f}")
            notify_buy(sym, actual_entry, alloc_value, signal_type, confidence)
            # A dry run writes its row as "dry_run:<signal>": no real order bought
            # it, so a later live run never counts it as the bot's shares.
            upsert_open_position(sym, actual_entry, today_key_et(), qty, alloc_value,
                                 signal_type if not client.dry_run else f"dry_run:{signal_type}",
                                 estimated=entry_is_estimated)

    save_state(state)

    # Send daily summary at market close
    maybe_send_daily_summary(log_file, total_equity, buying_power, regime)


# -----------------------------
# Main
# -----------------------------
def main() -> None:
    load_dotenv()

    # Initialize Supabase after env is loaded
    global supabase
    supabase_url = os.getenv("SUPABASE_URL")
    supabase_key = os.getenv("SUPABASE_SERVICE_KEY")
    if supabase_url and supabase_key:
        supabase = create_client(supabase_url, supabase_key)
        print_status("SUPABASE_INIT", "client initialized")
    else:
        print_status("SUPABASE_SKIP", "SUPABASE_URL or SUPABASE_SERVICE_KEY not set — trades won't sync")

    monitor.start_run()

    # League heartbeat — additive, fail-silent. Does NOT affect monitor.start_run()
    # or any trading logic. If the League project is unreachable, this no-ops.
    try:
        league_status.start_run("cron")
    except Exception:
        pass

    mode = get_env_str("MODE", "live").lower()
    if mode != "live":
        raise RuntimeError("This file is LIVE-only. Set MODE=live")

    symbols = parse_symbols_env("SYMBOLS", "SPY")
    scan_symbols = parse_symbols_env("SCAN_SYMBOLS", "")

    atr_period = get_env_int("ATR_PERIOD", 14)
    atr_vol_threshold = get_env_float("ATR_VOL_THRESHOLD", 0.01)

    trend_fast = get_env_int("TREND_FAST", 5)
    trend_slow = get_env_int("TREND_SLOW", 20)
    trend_strong_threshold = get_env_float("TREND_STRONG_THRESHOLD", 0.5)

    # Momentum-rotation config
    momentum_symbols_raw = get_env_str("MOMENTUM_SYMBOLS", "AAPL,MSFT,NVDA,AMZN,GOOGL,META,TSLA,QQQ,SPY")
    momentum_symbols = [s.strip().upper() for s in momentum_symbols_raw.split(",") if s.strip()]
    momentum_top_n = get_env_int("MOMENTUM_TOP_N", 3)
    momentum_sell_rank = get_env_int("MOMENTUM_SELL_RANK", 5)

    # Confidence score config
    confidence_min_threshold = get_env_float("CONFIDENCE_MIN_THRESHOLD", 0.3)

    # Breakout config
    breakout_lookback = get_env_int("BREAKOUT_LOOKBACK", 20)
    min_hold_days = get_env_int("MIN_HOLD_DAYS", 1)

    take_profit_base = get_env_float("TAKE_PROFIT_BASE", 0.04)
    stop_loss_base = get_env_float("STOP_LOSS_BASE", 0.02)

    base_position_size = get_env_float("BASE_POSITION_SIZE", 0.10)
    max_position_scale = get_env_float("MAX_POSITION_SCALE", 2.0)
    max_order_amount_usd = get_env_float("MAX_ORDER_AMOUNT_USD", 10.0)
    max_open_positions = get_env_int("MAX_OPEN_POSITIONS", 5)
    manage_all_positions = get_env_bool("MANAGE_ALL_POSITIONS", False)

    max_trades_per_day = get_env_int("MAX_TRADES_PER_DAY", 3)
    token_validity_minutes = get_env_int("TOKEN_VALIDITY_MINUTES", 15)
    poll_seconds = get_env_int("POLL_SECONDS", 900)
    run_once = get_env_bool("RUN_ONCE", False)
    dry_run = get_env_bool("DRY_RUN", False)

    withdraw_date = parse_withdraw_date_env()
    lockdown_days = get_env_int("LOCKDOWN_DAYS", 14)

    max_exposure_early = get_env_float("MAX_EXPOSURE_EARLY", 0.90)
    max_exposure_mid = get_env_float("MAX_EXPOSURE_MID", 0.75)
    max_exposure_late = get_env_float("MAX_EXPOSURE_LATE", 0.50)

    max_drawdown = get_env_float("MAX_DRAWDOWN", 0.08)
    daily_loss_limit = get_env_float("DAILY_LOSS_LIMIT", 0.03)
    loss_cooldown_days = get_env_int("LOSS_COOLDOWN_DAYS", 3)

    secret = os.getenv("PUBLIC_SECRET")
    if not secret or not secret.strip():
        raise RuntimeError("Missing PUBLIC_SECRET")

    ensure_dir("logs")
    log_file = os.path.join("logs", "trade_log.csv")

    append_log(
        log_file, "BOT_START",
        details=(
            f"symbols={symbols} scan={scan_symbols} "
            f"TP_BASE={take_profit_base:.4f} SL_BASE={stop_loss_base:.4f} "
            f"max_trades_day={max_trades_per_day} max_open={max_open_positions} "
            f"max_order=${max_order_amount_usd} base_pos={base_position_size} scale={max_position_scale} "
            f"poll={poll_seconds}s run_once={run_once} dry_run={dry_run} "
            f"withdraw_date={withdraw_date} lockdown_days={lockdown_days} "
            f"cap(early/mid/late)={max_exposure_early}/{max_exposure_mid}/{max_exposure_late} "
            f"max_dd={max_drawdown} daily_loss={daily_loss_limit} cooldown_days={loss_cooldown_days}"
        ),
    )
    print_status(
        "BOT_START",
        f"symbols={symbols} scan={scan_symbols} dry_run={dry_run} "
        f"withdraw_date={withdraw_date} max_open={max_open_positions}",
    )

    auth = PublicAuth(secret=secret, validity_minutes=token_validity_minutes, log_file=log_file)
    client = PublicClient(auth=auth, log_file=log_file, dry_run=dry_run)
    _ = client.get_account_id()

    while True:
        try:
            if os.path.exists(STOP_FILE):
                append_log(log_file, "STOPPED", details=f"{STOP_FILE} detected; stopping.")
                print_status("STOPPED", f"{STOP_FILE} detected; exiting")
                return

            if not is_market_hours_now():
                wait = max(60, seconds_until_next_open())
                append_log(log_file, "SLEEP", details=f"Outside market hours. Sleeping {wait}s.")
                print_status("SLEEP", f"outside market hours; next open in {wait // 60} min")
                if run_once:
                    return
                time.sleep(wait)
                continue

            run_live_cycle(
                client,
                log_file=log_file,
                symbols=symbols,
                scan_symbols=scan_symbols,
                momentum_symbols=momentum_symbols,
                momentum_top_n=momentum_top_n,
                momentum_sell_rank=momentum_sell_rank,
                confidence_min_threshold=confidence_min_threshold,
                breakout_lookback=breakout_lookback,
                min_hold_days=min_hold_days,
                max_trades_per_day=max_trades_per_day,
                max_order_amount_usd=max_order_amount_usd,
                max_open_positions=max_open_positions,
                atr_vol_threshold=atr_vol_threshold,
                take_profit_base=take_profit_base,
                stop_loss_base=stop_loss_base,
                trend_strong_threshold=trend_strong_threshold,
                base_position_size=base_position_size,
                max_position_scale=max_position_scale,
                withdraw_date=withdraw_date,
                lockdown_days=lockdown_days,
                max_exposure_early=max_exposure_early,
                max_exposure_mid=max_exposure_mid,
                max_exposure_late=max_exposure_late,
                max_drawdown=max_drawdown,
                daily_loss_limit=daily_loss_limit,
                loss_cooldown_days=loss_cooldown_days,
                manage_all_positions=manage_all_positions,
                atr_period=atr_period,
                trend_fast=trend_fast,
                trend_slow=trend_slow,
            )

        except Exception as e:
            append_log(log_file, "ERROR", details=str(e))
            print_status("ERROR", str(e))
            notify_error("run_live_cycle", str(e), severity="warning")
            # FIXED 2026-09-11 — why Discord used to report an error and then
            # "SUCCESS, Errors 0" in the same cycle.
            #
            # notify_error() (notify.py:165) only posts to Discord. The run
            # status at the bottom of this file is derived from
            # monitor.error_count / monitor.critical_error, which ONLY
            # monitor.log_error() increments. This handler called the former
            # and not the latter, so a cycle that aborted with an exception
            # still closed as 'success' with errors=0 — in bot_runs, in the
            # League mirror, and in the health monitor that reads them.
            #
            # That is the same failure pattern as the rest of this system:
            # nothing threw, and a surface confidently reported something
            # untrue. The exception is real, so it is now recorded as one.
            #
            # severity='warning' (not 'critical') is deliberate: a single
            # failed cycle should mark the run degraded, not mark the whole
            # bot as failed. Note monitor.critical_error is sticky for the
            # process lifetime, so 'critical' here would pin every later
            # cycle to 'failed' until the machine restarts.
            try:
                monitor.log_error("run_live_cycle", e, severity="warning")
            except Exception:
                pass

        if run_once:
            return

        time.sleep(max(30, poll_seconds))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        monitor.log_error("bot_main", e, severity="critical")
        raise
    finally:
        # Always mark the run as complete, even if killed or crashed
        final_status = (
            "failed" if monitor.critical_error
            else "warning" if monitor.error_count > 0
            else "success"
        )
        try:
            monitor.end_run(final_status)
        except Exception:
            pass
        # League end_run — additive, fail-silent. Closes the bot_runs row in the
        # League project and pushes a final heartbeat with the run outcome.
        try:
            league_status.end_run(
                status=final_status,
                trade_count=monitor.trade_count,
                error_count=monitor.error_count,
            )
        except Exception:
            pass
        try:
            notify_run_end(
                status=final_status,
                trades=monitor.trade_count,
                errors=monitor.error_count,
                duration_ms=int((datetime.now(timezone.utc) - monitor.start_time).total_seconds() * 1000) if monitor.start_time else 0,
            )
        except Exception:
            pass