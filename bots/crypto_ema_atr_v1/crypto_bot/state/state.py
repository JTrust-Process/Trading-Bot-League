# crypto_bot/state/state.py

import json
import os
from datetime import datetime, timezone
from crypto_bot.config.settings import STATE_FILE, PRICE_HISTORY_SIZE, get_initial_capital


def _default_state() -> dict:
    # Audit L3: pull capital from env (via get_initial_capital) instead of the
    # module-level constant so INITIAL_CAPITAL in .env / workflow actually works.
    return {
        "capital":            get_initial_capital(),
        "positions":          {},
        "price_history":      {},
        "consecutive_losses": {},
        "circuit_notified":   {},
        "last_daily_summary": "",
        # Cooldown: candle index at which a position last closed per symbol
        "last_exit_candle":   {},
        # Reconciliation: symbols where Public has crypto but state doesn't.
        # When True, BUYs for that symbol are blocked.
        "position_desync":    {},
        # M3: per-symbol UTC-day token to rate-limit "ATR fallback in effect" alerts
        "atr_fallback_notified": {},
        # Round 3d: BUY orders sent but not yet resolved, by symbol.
        "pending_buys":       {},
    }


def load_state() -> dict:
    # H1: try Supabase fallback only if local state.json is absent or unreadable.
    # Local cache (GHA actions/cache) is the primary; Supabase is the safety net
    # for cache misses / evictions. The import is local to avoid an import cycle
    # (state.py is imported by engine, which is imported by main, which loads
    # dotenv before settings reads env vars).
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r") as f:
                data = json.load(f)
            return _normalise(data)
        except (json.JSONDecodeError, OSError):
            pass

    try:
        from crypto_bot.state.remote import load_state_from_supabase
        remote = load_state_from_supabase()
        if remote is not None:
            print("[state] state.json missing/unreadable — restored from Supabase")
            return _normalise(remote)
    except Exception as e:
        print(f"[state] Supabase fallback failed: {e}")

    return _default_state()


def _normalise(data: dict) -> dict:
    """Apply default keys to a loaded state dict so downstream code can rely
    on every key being present."""
    data.setdefault("capital",            get_initial_capital())
    data.setdefault("positions",          {})
    data.setdefault("price_history",      {})
    data.setdefault("consecutive_losses", {})
    data.setdefault("circuit_notified",   {})
    data.setdefault("last_daily_summary", "")
    data.setdefault("last_exit_candle",   {})
    data.setdefault("position_desync",    {})
    data.setdefault("atr_fallback_notified", {})
    data.setdefault("pending_buys", {})
    return data


def save_state(state: dict) -> bool:
    """Write state.json (raises if that fails) and mirror it to Supabase.
    Returns True when the mirror was written too. Round 3d: the trader
    sends an order only when both copies hold its pending record; on Fly
    the file is lost when the machine restarts, so the mirror is the copy
    a restarted run reads."""
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp, STATE_FILE)
    try:
        from crypto_bot.state.remote import save_state_to_supabase
        return save_state_to_supabase(state) is not False
    except Exception as e:
        print(f"[state] Supabase mirror failed: {e}")
        return False


def append_price(state: dict, symbol: str, price: float) -> None:
    history = state.setdefault("price_history", {}).setdefault(symbol, [])
    history.append(price)
    if len(history) > PRICE_HISTORY_SIZE:
        state["price_history"][symbol] = history[-PRICE_HISTORY_SIZE:]

    # Monotonic candle counter (added 2026-08-08) — see candle_index().
    # Must increment on EVERY append, including after the history is
    # truncated, which is the whole reason it exists.
    idx = state.setdefault("candle_index", {})
    idx[symbol] = int(idx.get(symbol, len(history))) + 1


def candle_index(state: dict, symbol: str) -> int:
    """Monotonic count of candles observed for `symbol`.

    WHY THIS EXISTS (bug found 2026-08-08):

    `record_exit` and `candles_at_entry` used to store `len(price_history)`
    as a candle "index", and `candles_since_exit` / `candles_held` computed
    the difference against `len(price_history)` at read time.

    But `append_price` CAPS that list at PRICE_HISTORY_SIZE. Once it
    saturates — 20 hours in, on a 15-minute cadence, i.e. permanently —
    `len(history)` is a CONSTANT. So:

      * record_exit wrote PRICE_HISTORY_SIZE; candles_since_exit then
        returned PRICE_HISTORY_SIZE - PRICE_HISTORY_SIZE = 0, forever.
        The cooldown check `since_exit < COOLDOWN_CANDLES` was therefore
        ALWAYS TRUE, so after its first exit the bot could never open
        another position.

      * candles_at_entry was likewise PRICE_HISTORY_SIZE, making
        candles_held always 0, so `candles_held < MIN_HOLD_CANDLES` was
        always true and the EMA-crossover SELL was permanently suppressed —
        leaving STOP_LOSS and TAKE_PROFIT as the only ways out.

    Both failures were completely silent: the logs read as ordinary
    "cooldown active" and "too early to exit" lines.

    Migration: for existing state, the counter seeds from len(history) on
    first increment, which is the same magnitude the old scheme used. Stale
    last_exit_candle values therefore behave as "cooldown starts now" and
    then advance correctly, rather than staying pinned at zero.
    """
    return int(state.get("candle_index", {}).get(symbol, 0))


def get_price_history(state: dict, symbol: str) -> list:
    return state.get("price_history", {}).get(symbol, [])


def record_loss(state: dict, symbol: str) -> int:
    losses = state.setdefault("consecutive_losses", {})
    losses[symbol] = losses.get(symbol, 0) + 1
    return losses[symbol]


def record_win(state: dict, symbol: str) -> None:
    state.setdefault("consecutive_losses", {})[symbol] = 0
    state.setdefault("circuit_notified", {}).pop(symbol, None)


def get_consecutive_losses(state: dict, symbol: str) -> int:
    return state.get("consecutive_losses", {}).get(symbol, 0)


def is_circuit_broken(state: dict, symbol: str, threshold: int) -> bool:
    return get_consecutive_losses(state, symbol) >= threshold


def should_notify_circuit_broken(state: dict, symbol: str) -> bool:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return state.setdefault("circuit_notified", {}).get(symbol, "") != today


def mark_circuit_notified(state: dict, symbol: str) -> None:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    state.setdefault("circuit_notified", {})[symbol] = today


# ── Cooldown tracking (NEW) ───────────────────────────────────────────────────

def record_exit(state: dict, symbol: str) -> None:
    """
    Record the candle index at which a position was closed.
    Used to enforce a cooldown before re-entering the same symbol.

    Uses the monotonic candle_index, NOT len(price_history) — see
    candle_index() for why that distinction is load-bearing.
    """
    state.setdefault("last_exit_candle", {})[symbol] = candle_index(state, symbol)


def candles_since_exit(state: dict, symbol: str) -> int | None:
    """
    Returns number of candles elapsed since last exit on this symbol.
    Returns None if no prior exit recorded (no cooldown applies).
    """
    last_exit = state.get("last_exit_candle", {}).get(symbol)
    if last_exit is None:
        return None
    delta = candle_index(state, symbol) - int(last_exit)
    # Guard the migration boundary: a last_exit recorded under the old
    # len(history) scheme can exceed a freshly-seeded counter, which would
    # produce a negative "elapsed" and re-block entries. Treat as 0.
    return max(0, delta)


# ── Position desync tracking (NEW — startup reconciliation) ──────────────────
# When the bot loads state and finds Public has crypto but state.json doesn't,
# we mark the symbol as desynced and block all BUYs until manually resolved.

def mark_position_desync(state: dict, symbol: str, real_qty: float) -> None:
    """Flag a symbol as having a Public position not reflected in local state."""
    state.setdefault("position_desync", {})[symbol] = {
        "real_qty":   real_qty,
        "detected_at": datetime.now(timezone.utc).isoformat(),
    }


def is_position_desynced(state: dict, symbol: str) -> bool:
    return symbol in state.get("position_desync", {})


def clear_position_desync(state: dict, symbol: str) -> None:
    """Call when desync is resolved (e.g. position manually closed on Public)."""
    state.setdefault("position_desync", {}).pop(symbol, None)


# ── ATR-fallback rate-limited alerting (M3) ───────────────────────────────────

def should_notify_atr_fallback(state: dict, symbol: str) -> bool:
    """Return True at most once per UTC day per symbol so a persistent
    CoinGecko outage doesn't spam Discord."""
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return state.setdefault("atr_fallback_notified", {}).get(symbol, "") != today


def mark_atr_fallback_notified(state: dict, symbol: str) -> None:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    state.setdefault("atr_fallback_notified", {})[symbol] = today