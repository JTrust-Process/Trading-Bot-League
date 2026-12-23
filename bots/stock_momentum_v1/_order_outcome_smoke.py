"""
bots/stock_momentum_v1/_order_outcome_smoke.py — the stock bot books exits
and entries only from Public's order outcome (added 2026-12-23, independent
review F2, F9).

Hermetic: no network, no credentials. Broker, Supabase and monitor calls are
replaced by in-memory fakes.

Covers:
  * classify_order agrees with league_core.public_api.equities.classify_order
  * confirm_sell: FILLED proceeds; REJECTED books nothing; PARTIALLY_FILLED
    books the filled part only and records the working order; dry run is
    unchanged
  * reconcile_pending_orders: a working SELL that later FILLS is booked once
    and the position closed; one that is CANCELLED is cleared for a retry;
    one still working is reported and kept

Run:  python -B -m bots.stock_momentum_v1._order_outcome_smoke
CI sets SMOKE_STRICT=1: then a failed `import bot` is a hard fail, not a skip.
"""
from __future__ import annotations

import os
import sys
import tempfile
import types

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(os.path.dirname(_HERE))
for p in (_HERE, _ROOT):
    if p not in sys.path:
        sys.path.insert(0, p)

_PASS = 0
_FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global _PASS, _FAIL
    if cond:
        _PASS += 1
        print(f"  PASS  {name}")
    else:
        _FAIL += 1
        print(f"  FAIL  {name}  {detail}")


MATRIX = [
    {"status": "FILLED", "filledQuantity": "0.5", "averagePrice": "100"},
    {"status": "FILLED", "quantity": "0.3", "averagePrice": "10"},
    {"status": "FILLED"},
    {"status": "REJECTED", "rejectReason": "x"},
    {"status": "CANCELLED", "filledQuantity": "0.2", "averagePrice": "5"},
    {"status": "PARTIALLY_FILLED", "filledQuantity": "0.1", "averagePrice": "9"},
    {"status": "NEW"},
    {"status": "EXPIRED"},
    {"status": "FILLED", "filledQuantity": "nan"},
    {"status": "FILLED", "filledQuantity": "1", "averagePrice": "inf"},
    None, [], "x",
]


class FakeClient:
    def __init__(self, outcomes, dry_run=False):
        self.outcomes = outcomes  # order_id -> body
        self.dry_run = dry_run

    def get_order_outcome(self, order_id):
        import bot
        return bot.classify_order(self.outcomes.get(order_id))


def main() -> int:
    print("=" * 64)
    print("stock_momentum_v1 — order outcome booking")
    print("=" * 64)
    strict = os.getenv("SMOKE_STRICT", "0").strip().lower() in ("1", "true", "yes", "on")
    try:
        import bot
        from league_core.public_api import equities as EQ
    except Exception as e:  # noqa: BLE001
        if strict:
            print(f"  FAIL  SMOKE_STRICT=1 and the bot could not be imported: {e!r}")
            return 1
        print(f"  SKIP  bot.py not importable here ({e!r}); set SMOKE_STRICT=1 in CI")
        return 0

    for body in MATRIX:
        a, b = bot.classify_order(body), EQ.classify_order(body)
        keys = ("outcome", "status", "filled_quantity", "average_price", "terminal")
        check(f"classify parity {body!r:.50}", all(a[k] == b[k] for k in keys), f"{a} vs {b}")

    booked: list = []
    closed: list = []
    opened: list = []
    _real = {n: getattr(bot, n) for n in ("close_position", "upsert_open_position")}
    bot.log_trade = lambda **kw: booked.append(kw)
    bot.close_position = lambda *a, **kw: closed.append(a)
    bot.upsert_open_position = lambda *a, **kw: opened.append(a)
    bot.monitor = types.SimpleNamespace(log_event=lambda *a, **k: None, log_error=lambda *a, **k: None,
                                        trade_count=0, error_count=0)
    log = os.path.join(tempfile.mkdtemp(), "x.csv")

    c = FakeClient({"f": {"status": "FILLED", "filledQuantity": "0.01118", "averagePrice": "480"}})
    ss: dict = {}
    got = bot.confirm_sell(c, {"orderId": "f"}, "MSFT", 0.01118, "dynamic_sl", log, ss, entry_price=500.0)
    check("FILLED sell proceeds with Public's quantity and price",
          got == {"qty": 0.01118, "price": 480.0} and not booked and "pending_order" not in ss)

    c = FakeClient({"r": {"status": "REJECTED"}})
    ss = {}
    got = bot.confirm_sell(c, {"orderId": "r"}, "MSFT", 0.01118, "dynamic_sl", log, ss, entry_price=500.0)
    check("REJECTED sell: None, nothing booked, nothing pending", got is None and not booked and "pending_order" not in ss)

    c = FakeClient({"p": {"status": "PARTIALLY_FILLED", "filledQuantity": "0.005", "averagePrice": "480"}})
    ss = {"entry_price": 500.0}
    got = bot.confirm_sell(c, {"orderId": "p"}, "MSFT", 0.01118, "dynamic_sl", log, ss, entry_price=500.0)
    check("PARTIAL sell: None, filled part booked once, order recorded as working",
          got is None and len(booked) == 1 and abs(booked[0]["amount_usd"] - 2.4) < 1e-9
          and ss.get("pending_order", {}).get("order_id") == "p" and ss["entry_price"] == 500.0)

    c.dry_run = True
    got = bot.confirm_sell(c, {"orderId": "d"}, "MSFT", 0.01, "dynamic_sl", log, {}, entry_price=500.0)
    check("dry run unchanged: proceeds with the requested quantity", got == {"qty": 0.01, "price": None})

    # Reconcile: the partial completes.
    booked.clear()
    state = {"symbols": {"MSFT": ss}}
    c = FakeClient({"p": {"status": "FILLED", "filledQuantity": "0.01118", "averagePrice": "482"}})
    left = bot.reconcile_pending_orders(c, state, log)
    check("working SELL that FILLED later: booked the remainder once, closed, state cleared",
          left == 0 and len(booked) == 1 and abs(booked[0]["amount_usd"] - (0.01118 - 0.005) * 482) < 1e-9
          and closed and "pending_order" not in ss and "entry_price" not in ss)

    # Reconcile: still working, then cancelled.
    booked.clear(); closed.clear()
    ss2 = {"pending_order": {"order_id": "w", "side": "SELL", "qty": 0.01, "strategy": "dynamic_sl",
                             "filled_booked": 0.0, "entry_price": 500.0}}
    state = {"symbols": {"AAPL": ss2}}
    c = FakeClient({"w": {"status": "NEW"}})
    check("still-working order is kept and reported", bot.reconcile_pending_orders(c, state, log) == 1
          and "pending_order" in ss2 and not booked)
    c = FakeClient({"w": {"status": "CANCELLED"}})
    check("cancelled order is cleared for a retry, nothing booked",
          bot.reconcile_pending_orders(c, state, log) == 0 and "pending_order" not in ss2 and not booked and not closed)

    # Reconcile: a working BUY that fills opens the position at Public's price.
    ss3 = {"pending_order": {"order_id": "b", "side": "BUY", "amount": 10.0, "strategy": "momentum",
                             "filled_booked": 0.0, "entry_price": None}}
    state = {"symbols": {"NVDA": ss3}}
    c = FakeClient({"b": {"status": "FILLED", "filledQuantity": "0.05", "averagePrice": "200"}})
    check("working BUY that FILLED later: booked, position opened, entry state set",
          bot.reconcile_pending_orders(c, state, log) == 0 and opened and ss3.get("entry_price") == 200.0
          and booked and booked[-1]["side"] == "BUY")

    # ── Independent re-check R2: a loss exit that fills late keeps the cooldown.
    booked.clear(); closed.clear()
    ss = {"entry_price": 500.0, "cooldown_until": ""}
    c = FakeClient({"sl": {"status": "NEW"}})
    got = bot.confirm_sell(c, {"orderId": "sl"}, "MSFT", 0.01118, "dynamic_sl", log, ss,
                           entry_price=500.0, cooldown_days=3)
    check("R2 stop-loss still working: no cooldown yet, cooldown carried with the order",
          got is None and not ss.get("cooldown_until") and ss["pending_order"].get("cooldown_days") == 3)
    c = FakeClient({"sl": {"status": "FILLED", "filledQuantity": "0.01118", "averagePrice": "480"}})
    bot.reconcile_pending_orders(c, {"symbols": {"MSFT": ss}}, log)
    check("R2 stop-loss filled next cycle: 3-day cooldown set, as for an immediate fill",
          bool(ss.get("cooldown_until")) and bot.should_halt_symbol(ss) and closed, str(ss))
    ss = {"entry_price": 500.0, "cooldown_until": ""}
    c = FakeClient({"tp": {"status": "NEW"}})
    bot.confirm_sell(c, {"orderId": "tp"}, "MSFT", 0.01118, "dynamic_tp", log, ss, entry_price=500.0)
    c = FakeClient({"tp": {"status": "FILLED", "filledQuantity": "0.01118", "averagePrice": "520"}})
    bot.reconcile_pending_orders(c, {"symbols": {"MSFT": ss}}, log)
    check("R2 take-profit filled late: no cooldown (only loss exits start one)", not ss.get("cooldown_until"), str(ss))
    ss = {"entry_price": 500.0, "cooldown_until": ""}
    c = FakeClient({"pc": {"status": "CANCELLED", "filledQuantity": "0.005", "averagePrice": "480"}})
    bot.confirm_sell(c, {"orderId": "pc"}, "MSFT", 0.01118, "max_drawdown", log, ss,
                     entry_price=500.0, cooldown_days=3)
    check("R2 loss exit partly filled then cancelled: cooldown set", bool(ss.get("cooldown_until")), str(ss))

    # ── Independent re-check R3: a BUY partly filled, then cancelled, is tracked.
    booked.clear(); opened.clear()
    ss = {}
    c = FakeClient({"pb": {"status": "CANCELLED", "filledQuantity": "0.0125", "averagePrice": "600"}})
    got = bot.confirm_buy(c, {"orderId": "pb"}, "SPY", 15.0, "dip", log, ss)
    check("R3 BUY partly filled then cancelled: filled part booked once",
          got is None and len(booked) == 1 and booked[0]["side"] == "BUY", str(booked))
    check("R3 BUY partly filled then cancelled: position row, entry price and date recorded",
          opened and abs(opened[-1][3] - 0.0125) < 1e-12 and ss.get("entry_price") == 600.0
          and bool(ss.get("entry_date")) and "pending_order" not in ss, f"{opened} {ss}")
    booked.clear(); opened.clear(); ss = {}
    c = FakeClient({"rb": {"status": "REJECTED"}})
    bot.confirm_buy(c, {"orderId": "rb"}, "SPY", 15.0, "dip", log, ss)
    check("R3 BUY rejected with nothing filled: nothing booked or opened", not booked and not opened and not ss)

    # ── Independent re-check R4: a working order survives a failed mirror write.
    import copy

    class Res:
        def __init__(self, data):
            self.data = data

    class StateTable:
        def __init__(self, rows, fail_write):
            self.rows, self.fail_write = rows, fail_write

        def select(self, *a, **k):
            return self

        def execute(self):
            return Res(copy.deepcopy(self.rows))

        def upsert(self, rows, **k):
            if self.fail_write:
                raise RuntimeError("bot_state write outage")
            self.rows[:] = rows
            return self

    class SB:
        def __init__(self, rows, fail_write):
            self.t = StateTable(rows, fail_write)

        def table(self, name):
            return self.t

    errs: list = []
    bot.monitor = types.SimpleNamespace(log_event=lambda *a, **k: None,
                                        log_error=lambda stage, e, **k: errs.append((stage, k.get("severity"))),
                                        trade_count=0, error_count=0)
    orig_sb, orig_file = bot.supabase, bot.STATE_FILE
    try:
        bot.STATE_FILE = os.path.join(tempfile.mkdtemp(), "state.json")
        old = [{"symbol": "MSFT", "state": {"entry_price": 500.0}}]
        bot.supabase = SB(old, fail_write=True)
        st = {"symbols": {"MSFT": {"entry_price": 500.0, "pending_order": {
            "order_id": "w1", "side": "SELL", "qty": 0.01, "submitted_at": "2026-12-23T01:00:00"}}}}
        bot.save_state(st)
        got = bot.load_state()
        check("R4 mirror write failed, mirror returns the older row: pending SELL still known",
              (got["symbols"].get("MSFT") or {}).get("pending_order", {}).get("order_id") == "w1", str(got))
        check("R4 one copy saved: no critical alert", not any(s == "critical" for _, s in errs), str(errs))
        bot.STATE_FILE = "/nonexistent-dir/state.json"
        bot.save_state(st)
        check("R4 working order saved nowhere: critical alert raised",
              ("pending_order_not_saved", "critical") in errs, str(errs))
        bot.STATE_FILE = os.path.join(tempfile.mkdtemp(), "state.json")
        bot.supabase = SB([], fail_write=False)
        errs.clear()
        bot.save_state({"symbols": {"MSFT": {"entry_price": 1.0}}})
        check("R4 no working order: normal save, no alert", not errs and bot.load_state()["symbols"]["MSFT"]["entry_price"] == 1.0)
    finally:
        bot.supabase, bot.STATE_FILE = orig_sb, orig_file

    # ── Independent re-check R5: a stuck order is escalated, never resubmitted.
    errs.clear()
    ss = {"pending_order": {"order_id": "gone", "side": "SELL", "qty": 0.01, "strategy": "dynamic_sl",
                            "filled_booked": 0.0, "entry_price": 500.0,
                            "submitted_at": bot.utcnow().isoformat(), "lookup_failures": 0}}
    st = {"symbols": {"MSFT": ss}}
    c = FakeClient({})                       # Public never finds it
    sev = []
    for _ in range(3):
        errs.clear()
        left = bot.reconcile_pending_orders(c, st, log)
        sev.append(sorted({s_ for _, s_ in errs}))
    check("R5 lookup fails 3 runs: kept pending, critical (run failed) on the third run",
          left == 1 and "pending_order" in ss and sev[0] == ["warning"] and sev[1] == ["warning"]
          and sev[2] == ["critical"], str(sev))
    errs.clear()
    ss2 = {"pending_order": {"order_id": "old", "side": "SELL", "qty": 0.01, "strategy": "dynamic_sl",
                             "filled_booked": 0.0, "entry_price": 500.0,
                             "submitted_at": "2026-01-01T00:00:00", "lookup_failures": 0}}
    c = FakeClient({"old": {"status": "NEW"}})
    bot.reconcile_pending_orders(c, {"symbols": {"AAPL": ss2}}, log)
    check("R5 order working for more than 72 hours: critical", ("order_stuck", "critical") in errs, str(errs))

    # R2: every loss exit passes the cooldown to confirm_sell (source check:
    # the exits run inside run_live_cycle, which needs a full market fixture).
    import inspect
    import re as _re
    src = inspect.getsource(bot.run_live_cycle)
    for strat in ("daily_loss_limit", "max_drawdown", "dynamic_sl"):
        m = _re.search(r'confirm_sell\(client, result, sym, qty, "%s"[^)]*\)' % strat, src)
        check(f"R2 {strat} exit passes cooldown_days to confirm_sell",
              bool(m) and "cooldown_days=loss_cooldown_days" in m.group(0), m.group(0) if m else "not found")

    # Round 3 / 3b: the bot sells only what its open ledger row says it owns.
    class _Q:
        def __init__(self, sb, t):
            self.sb, self.t, self.f, self.upd, self.ins = sb, t, [], None, None
        def select(self, *a): return self
        def eq(self, k, v): self.f.append((k, v)); return self
        def update(self, v): self.upd = v; return self
        def insert(self, v): self.ins = v; return self
        def execute(self):
            if self.sb.fail or (self.sb.fail_writes and (self.upd or self.ins)):
                raise RuntimeError("positions outage")
            if self.ins:
                self.sb.rows.append(dict(self.ins)); return types.SimpleNamespace(data=[self.ins])
            hit = [r for r in self.sb.rows if all(r.get(k) == v for k, v in self.f)]
            if self.upd:
                for r in hit:
                    r.update(self.upd)
            return types.SimpleNamespace(data=hit)
    class _SB:
        def __init__(self, rows, fail=False):
            self.rows, self.fail, self.fail_writes = rows, fail, False
        def table(self, t): return _Q(self, t)
    saved_sb = bot.supabase
    _LB = getattr(bot, "_LEDGER_BLOCKED", {})
    rows = [{"symbol": "SCHD", "status": "open", "quantity": 0.2}]
    bot.supabase = _SB(rows)
    check("owned qty: open ledger row -> ok 0.2", bot.bot_owned_quantity("SCHD", {}) == ("ok", 0.2))
    check("owned qty: no open row -> none, whatever saved state says (N1)",
          bot.bot_owned_quantity("SGOV", {"entry_qty": 0.3, "entry_price": 100.0}) == ("none", 0.0))
    ss3: dict = {}
    bot.reduce_recorded_quantity("SCHD", ss3, 0.05)
    check("partial sell lowers the ledger row", abs(rows[0]["quantity"] - 0.15) < 1e-12, f"{rows}")
    rows[0]["quantity"] = 0.2
    ss5: dict = {}
    c = FakeClient({"pp": {"status": "CANCELLED", "filledQuantity": "0.05", "averagePrice": "27"}})
    bot.confirm_sell(c, {"orderId": "pp"}, "SCHD", 0.2, "dynamic_sl", log, ss5, entry_price=28.0)
    check("partly filled then cancelled exit lowers the row to 0.15",
          abs(rows[0]["quantity"] - 0.15) < 1e-12, f"{rows}")
    bot.supabase.fail_writes = True
    bot.reduce_recorded_quantity("SCHD", ss5, 0.05)
    check("failed ledger write after a sale blocks the symbol (no sale until a person checks)",
          bot.bot_owned_quantity("SCHD", ss5)[0] == "unreadable")
    st_ = {"symbols": {}}
    for _sym, _why in list(_LB.items()):
        st_["symbols"].setdefault(_sym, {})["ledger_blocked"] = _why
    _LB.clear()
    check("the block persists in state after the process forgets it",
          bot.bot_owned_quantity("SCHD", st_["symbols"].get("SCHD", {}))[0] == "unreadable")
    bot.supabase.fail_writes = False
    bot.supabase = _SB(rows, fail=True)
    check("owned qty: ledger unreadable -> unreadable (never the broker qty)",
          bot.bot_owned_quantity("SCHD", {}) == ("unreadable", 0.0))
    bot.supabase = None
    check("owned qty: no database client -> unreadable", bot.bot_owned_quantity("SCHD", {})[0] == "unreadable")

    # Round 3b (coordinator): random sequences of buys, partial fills, closes,
    # restarts, failed writes and owner purchases. Invariant: the bot never
    # sells more than it bought and still holds (so never the owner's shares).
    import random as _random
    worst = []
    sells, closes = [0], [0]
    for seed in range(400):
        R = _random.Random(seed)
        sb = _SB([])
        bot.supabase = sb
        _LB.clear()
        state = {"symbols": {}}
        bot_true = 0.0      # shares the bot really owns
        owner = 0.0
        bot_sold_owner = 0.0
        for _step in range(40):
            op = R.choice(["buy", "owner", "sell", "sell", "restart", "flaky"])
            sb.fail_writes = R.random() < 0.2
            ss = state["symbols"].setdefault("SCHD", {})
            if op == "buy" and bot_true == 0:
                q = round(R.uniform(0.01, 1.0), 5)
                bot_true += q          # the fill happens at Public either way
                _real["upsert_open_position"]("SCHD", 28.0, "2026-12-01", q, q * 28.0, "t")
            elif op == "owner":
                owner += round(R.uniform(0.01, 1.0), 5)
            elif op == "sell":
                acct = bot_true + owner
                status, owned = bot.bot_owned_quantity("SCHD", ss)
                if status != "ok" or acct <= 0:
                    continue
                qty = min(acct, owned)
                sells[0] += 1
                frac = R.choice([1.0, 1.0, 0.5, 0.0])
                sold = round(qty * frac, 8)
                bot_sold_owner += max(0.0, sold - bot_true)
                take_bot = min(sold, bot_true)
                bot_true -= take_bot
                owner -= (sold - take_bot)
                if frac == 1.0:
                    _real["close_position"]("SCHD", 27.0, -0.03, -0.1, "dynamic_sl")
                    closes[0] += 1
                elif sold > 0:
                    bot.reduce_recorded_quantity("SCHD", ss, sold)
            elif op == "restart":
                for _sym, _why in list(_LB.items()):
                    state["symbols"].setdefault(_sym, {})["ledger_blocked"] = _why
                _LB.clear()
                if R.random() < 0.3:   # saved state lost or stale, except the block
                    keep = {k: v for k, v in ss.items() if k == "ledger_blocked"}
                    state["symbols"]["SCHD"] = dict(keep, entry_qty=R.uniform(0, 2))
            elif op == "flaky":
                sb.fail = R.random() < 0.5
                if sb.fail:
                    st, _ = bot.bot_owned_quantity("SCHD", ss)
                    if st == "ok":
                        worst.append(("read failed but ok", seed))
                sb.fail = False
        if bot_sold_owner > 1e-9:
            worst.append((seed, round(bot_sold_owner, 8)))
    check("random sequences (400 x 40 steps): the bot never sells the owner's shares",
          not worst, str(worst[:5]))
    check("random sequences really exercise sells and closes (not vacuous)",
          sells[0] > 1000 and closes[0] > 300, f"sells={sells[0]} closes={closes[0]}")
    _LB.clear()
    bot.supabase = saved_sb
    # Round 3b (N3): dollar baselines follow the managed quantity.
    ss6 = {"peak_value": 18.0, "day_start_value": 16.5}
    bot.rescale_baselines(ss6, 0.2, 0.6)
    check("first run after upgrade: whole-holding peak scaled to the bot's 0.2 of 0.6",
          abs(ss6["peak_value"] - 6.0) < 1e-9 and abs(ss6["day_start_value"] - 5.5) < 1e-9
          and ss6["baseline_qty"] == 0.2, str(ss6))
    bot.rescale_baselines(ss6, 0.1, 0.5)
    check("partial sale 0.2 -> 0.1: baselines halve (no false daily loss)",
          abs(ss6["peak_value"] - 3.0) < 1e-9 and abs(ss6["day_start_value"] - 2.75) < 1e-9, str(ss6))
    before = dict(ss6)
    bot.rescale_baselines(ss6, 0.1, 0.5)
    check("same quantity: unchanged", ss6 == before)
    check("exit loop rescales before the drawdown checks",
          0 < inspect.getsource(bot.run_live_cycle).find("rescale_baselines(")
          < inspect.getsource(bot.run_live_cycle).find('peak = max(float(sstate.get("peak_value")'))

    src_all = inspect.getsource(bot.run_live_cycle)
    check("exit snapshots are gated on bot_owned_quantity before any sell",
          src_all.find("bot_owned_quantity(") != -1
          and src_all.find("bot_owned_quantity(") < src_all.find("place_market_sell_quantity("))
    # P2: every exit closes the ledger row before the notification, and the
    # notification cannot raise out of the run.
    import re as _re2
    closes = [m.start() for m in _re2.finditer(r"\bclose_position\(sym", src_all)]
    raw_notifies = [m.start() for m in _re2.finditer(r"(?<!_)\bnotify_sell\(sym", src_all)]
    safe = [m.start() for m in _re2.finditer(r"_notify_sell_safe\(sym", src_all)]
    check("P2 no exit calls notify_sell directly; six exits close then notify",
          not raw_notifies and len(closes) == 6 and len(safe) == 6
          and all(c < n for c, n in zip(sorted(closes), sorted(safe))), f"{closes} {safe} {raw_notifies}")
    bot_notify = bot.notify_sell
    bot.notify_sell = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("discord down"))
    try:
        bot._notify_sell_safe("SCHD", 1.0, 0.0, 0.0, 1.0, "x"); ok_n = True
    except Exception:
        ok_n = False
    bot.notify_sell = bot_notify
    check("P2 a failing notification does not raise", ok_n)
    check("P1 run_live_cycle sets the save-before-send hooks before any order",
          0 < src_all.find("presubmit_hooks(client, state)") < src_all.find("reconcile_pending_orders(")
          and src_all.find("presubmit_hooks(client, state)") < src_all.find("place_market_sell_quantity("))
    check("unsellable dust with no record is logged, not alerted",
          'append_log(log_file, "DUST_HOLDING"' in src_all)

    # Round 3 (reviewer B4/B5): a lost answer to an order POST is not a refusal.
    cl = object.__new__(bot.PublicClient)
    cl.auth = types.SimpleNamespace(auth_headers=lambda: {})
    real_post = bot.requests.post
    pay = {"orderId": "u1"}
    def _raise(*a, **k):
        raise bot.requests.Timeout("synthetic")
    def _resp(code, body=None):
        r = types.SimpleNamespace(status_code=code, ok=code < 400, text="x")
        def _j():
            if body is None:
                raise ValueError("no json")
            return body
        r.json = _j
        def _rfs():
            if code >= 400:
                raise bot.requests.HTTPError(str(code))
        r.raise_for_status = _rfs
        return r
    for label, post in (("timeout", _raise), ("503", lambda *a, **k: _resp(503)),
                        ("408", lambda *a, **k: _resp(408)), ("unreadable 200", lambda *a, **k: _resp(200))):
        bot.requests.post = post
        got = cl._submit_order("A", pay, "SELL", "MSFT")
        check(f"submission {label}: order id kept, submission_unknown, no raise",
              got.get("orderId") == "u1" and got.get("submission_unknown") is True, str(got))
    bot.requests.post = lambda *a, **k: _resp(400, {"m": "x"})
    try:
        cl._submit_order("A", pay, "SELL", "MSFT"); raised = False
    except Exception:
        raised = True
    check("submission 400: definite refusal still raises", raised)
    bot.requests.post = lambda *a, **k: _resp(200, {"orderId": "u1"})
    got = cl._submit_order("A", pay, "SELL", "MSFT")
    check("submission 200: normal result", got == {"orderId": "u1", "response": {"orderId": "u1"}}, str(got))
    bot.requests.post = real_post
    # Round 3c (P1): each live order is saved as pending BEFORE the POST.
    import copy as _copy
    saved_states: list = []
    real_save = bot.save_state
    bot.save_state = lambda st: (saved_states.append(_copy.deepcopy(st)), True)[1]
    st7 = {"symbols": {"MSFT": {"entry_price": 500.0}}}
    bot.presubmit_hooks(cl, st7)
    seen_before_post = []
    def _post_then_die(*a, **k):
        seen_before_post.append(
            ((saved_states[-1]["symbols"].get("MSFT") or {}).get("pending_order") or {}).get("order_id"))
        raise SystemExit("process killed after the POST")
    bot.requests.post = _post_then_die
    try:
        cl._submit_order("A", {"orderId": "k1", "quantity": "0.01118"}, "SELL", "MSFT")
    except SystemExit:
        pass
    check("P1 pending order saved before the POST", seen_before_post == ["k1"], str(seen_before_post))
    booked.clear(); closed.clear()
    restarted = _copy.deepcopy(saved_states[-1])
    left = bot.reconcile_pending_orders(
        FakeClient({"k1": {"status": "FILLED", "filledQuantity": "0.01118", "averagePrice": "480"}}),
        restarted, log)
    check("P1 after a restart mid-sale: the order is looked up and booked once (no resend)",
          left == 0 and len(booked) == 1 and len(closed) == 1
          and "pending_order" not in restarted["symbols"]["MSFT"], f"{booked} {closed}")
    posts = []
    bot.requests.post = lambda *a, **k: posts.append(1)
    bot.save_state = lambda st: False
    try:
        cl._submit_order("A", {"orderId": "k2", "quantity": "0.01"}, "SELL", "MSFT"); raised = False
    except RuntimeError:
        raised = True
    check("P1 state cannot be saved: nothing sent", raised and posts == []
          and "pending_order" not in st7["symbols"]["MSFT"], str(st7))
    bot.save_state = lambda st: True
    bot.requests.post = lambda *a, **k: _resp(400, {"m": "x"})
    try:
        cl._submit_order("A", {"orderId": "k3", "quantity": "0.01"}, "SELL", "MSFT")
    except Exception:
        pass
    check("P1 definite refusal drops the saved record", "pending_order" not in st7["symbols"]["MSFT"])
    bot.requests.post = lambda *a, **k: _resp(200, {"orderId": "k4"})
    cl._submit_order("A", {"orderId": "k4", "quantity": "0.01"}, "SELL", "MSFT")
    got = bot.confirm_sell(FakeClient({"k4": {"status": "FILLED", "filledQuantity": "0.01", "averagePrice": "480"}}),
                           {"orderId": "k4"}, "MSFT", 0.01, "dynamic_sl", log, st7["symbols"]["MSFT"])
    check("P1 filled at once: the saved record is cleared (no double booking next run)",
          got and "pending_order" not in st7["symbols"]["MSFT"])
    cl.on_submit = cl.on_refused = None
    bot.save_state = real_save
    bot.requests.post = real_post

    # The lost-answer order is then looked up, and Public not finding it yet
    # records it as working instead of resending next run.
    ss4: dict = {}
    got = bot.confirm_sell(FakeClient({}), {"orderId": "u1", "submission_unknown": True},
                           "MSFT", 0.01, "dynamic_sl", log, ss4, entry_price=500.0)
    check("unknown submission not found yet: recorded as working (no resend)",
          got is None and ss4.get("pending_order", {}).get("order_id") == "u1"
          and ss4["pending_order"].get("lookup_failures") == 1, str(ss4))

    # Round 3d (reviewer P3): an order recovered after its booking was lost
    # from state is not booked a second time.
    real_tr = bot.league_status.trade_recorded
    for rec, label in ((True, "already in the trade log"), (False, "not in the trade log")):
        booked.clear(); closed.clear()
        bot.league_status.trade_recorded = lambda oid, _r=rec: _r
        stale = {"symbols": {"MSFT": {"pending_order": {
            "order_id": "k9", "side": "SELL", "qty": 0.01, "strategy": "presubmit",
            "filled_booked": 0.0, "entry_price": 500.0, "lookup_failures": 0,
            "submitted_at": "2026-12-23T00:00:00"}}}}
        left = bot.reconcile_pending_orders(
            FakeClient({"k9": {"status": "FILLED", "filledQuantity": "0.01", "averagePrice": "480"}}),
            stale, log)
        want = 0 if rec else 1
        check(f"P3 recovered SELL {label}: booked {want}x, row closed, record cleared",
              left == 0 and len(booked) == want and len(closed) == 1
              and "pending_order" not in stale["symbols"]["MSFT"], f"{booked} {closed}")
        if not rec:
            check("P3 first booking carries Public's order id", booked[0].get("order_id") == "k9", str(booked))
    booked.clear(); closed.clear()
    bot.league_status.trade_recorded = lambda oid: None
    stale = {"symbols": {"MSFT": {"pending_order": {
        "order_id": "k9", "side": "SELL", "qty": 0.01, "strategy": "presubmit",
        "filled_booked": 0.0, "entry_price": 500.0, "lookup_failures": 0,
        "submitted_at": "2026-12-23T00:00:00"}}}}
    left = bot.reconcile_pending_orders(
        FakeClient({"k9": {"status": "FILLED", "filledQuantity": "0.01", "averagePrice": "480"}}), stale, log)
    check("P3 trade log unreadable: nothing booked or closed, kept pending, counts toward escalation",
          left == 1 and not booked and not closed
          and stale["symbols"]["MSFT"]["pending_order"]["lookup_failures"] == 1, str(stale))
    bot.league_status.trade_recorded = real_tr

    # Round 3d: a row written by a dry run is never the bot's in live mode.
    real_read = bot.read_open_position_row
    bot.read_open_position_row = lambda s: (True, {"quantity": 0.2, "strategy": "dry_run:momentum"})
    os.environ["DRY_RUN"] = "0"
    check("dry-run ledger row is not owned in live mode",
          bot.bot_owned_quantity("SCHD", {}) == ("none", 0.0))
    bot.read_open_position_row = lambda s: (True, {"quantity": 0.2, "strategy": "momentum"})
    check("live row is owned", bot.bot_owned_quantity("SCHD", {}) == ("ok", 0.2))
    bot.read_open_position_row = real_read
    src = open(bot.__file__).read()
    # Round 3d: with a mirror configured, the pre-send record must reach it.
    sent = []
    bot.requests.post = lambda *a, **k: sent.append(1)
    real_mirror, real_sb, real_file = bot._save_state_mirror, bot.supabase, bot.STATE_FILE
    bot.STATE_FILE = os.path.join(tempfile.mkdtemp(), "state.json")
    bot.supabase = object()
    bot._save_state_mirror = lambda st: False
    st8 = {"symbols": {"MSFT": {}}}
    bot.presubmit_hooks(cl, st8)
    try:
        cl._submit_order("A", {"orderId": "m1", "quantity": "0.01"}, "SELL", "MSFT"); raised = False
    except RuntimeError:
        raised = True
    check("3d mirror not written (file only, lost on restart): nothing sent",
          raised and not sent and "pending_order" not in st8["symbols"]["MSFT"])
    bot._save_state_mirror, bot.supabase, bot.STATE_FILE = real_mirror, real_sb, real_file
    cl.on_submit = cl.on_refused = None
    bot.requests.post = real_post
    check("live BUY books Public's filled quantity even without a price (no dollars/price estimate)",
          'if fill["qty"]:\n' in src and 'dry_run:{signal_type}' in src)

    print(f"\n{_PASS} passed, {_FAIL} failed")
    return 0 if _FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
