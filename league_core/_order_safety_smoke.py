"""
league_core/_order_safety_smoke.py — order outcome, exit guard and trade-count
regression tests (added 2026-12-23, independent review F2, F3, F5, F6, F7, F9).

Hermetic: no network, no credentials. Every League / broker call is replaced
by an in-memory fake.

Covers:
  * equities.classify_order: Public order statuses -> filled / partial /
    failed / pending; never books what it cannot see (F2, F7)
  * ETF _apply_order_outcome: a rejected SELL books nothing; a partial SELL
    keeps the rest open; a pending order is recorded and later resolved into
    ONE cumulative bot_trades row (F2, F7)
  * ETF _live_exit_quantity: paper lot, inconsistent ledger, unknown or zero
    holding are refused; the sell is capped at what is held (F1, F5)
  * ETF state: a failed ledger read is reported, not read as "nothing held" (F6)
  * risk: the trade-count timestamp is URL-encoded, a failed count refuses
    OPEN orders, and the daily cap refuses at exactly the cap (F9)

Run:  python -B -m league_core._order_safety_smoke   (exit 0 = all pass)
"""
from __future__ import annotations

import os
import sys
import types
from datetime import datetime, timezone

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


# ── In-memory League fake (bot_positions / bot_trades / bot_events) ─────────

class FakeLeague:
    def __init__(self, open_symbols=None):
        self.positions: dict[str, dict] = {}
        self.trades: list[dict] = []
        self.events: list[str] = []
        self.closed: list[dict] = []
        self.ledger_ok = True

    # helpers the ETF module calls
    def _config(self):
        return {"url": "http://fake.invalid", "key": "k", "bot_id": "etf_rotation_v1"}

    def get_open_symbols(self, asset_class=None):
        if not self.ledger_ok:
            return None
        return sorted(self.positions)

    def _get_open_position(self, cfg, symbol):
        p = self.positions.get(symbol)
        return dict(p, id=symbol) if p else None

    def get_open_positions(self, asset_class=None):
        if not self.ledger_ok:
            return None
        return [dict(p, symbol=s, id=s) for s, p in sorted(self.positions.items())]

    def read_open_position(self, symbol, cfg=None):
        if not self.ledger_ok:
            return False, None
        return True, self._get_open_position(cfg, symbol)

    def log_event(self, event_type, **kw):
        self.events.append(event_type)

    def log_trade(self, symbol, side, asset_class, **kw):
        oid = kw.get("order_id")
        if oid and any(t.get("order_id") == oid for t in self.trades):
            return  # unique (bot_id, order_id), as in the real table
        self.trades.append(dict(kw, symbol=symbol, side=side))

    def update_trade_fill(self, order_id, **kw):
        for t in self.trades:
            if t.get("order_id") == order_id:
                t.update({k: v for k, v in kw.items() if k != "metadata"})
                return True
        return False

    def upsert_position(self, symbol, asset_class, **kw):
        row = self.positions.setdefault(symbol, {"symbol": symbol, "is_paper": False})
        for k in ("quantity", "entry_price", "amount_usd", "metadata"):
            row[k] = kw.get(k) if k != "metadata" else (kw.get(k) or {})
        if "is_paper" not in row:
            row["is_paper"] = bool(kw.get("is_paper"))

    def close_position(self, symbol, **kw):
        row = self.positions.pop(symbol, None)
        if row is not None:
            self.closed.append(dict(row, **kw))


def _outcome(status, filled=None, avg=None, qty=None):
    from league_core.public_api import equities as EQ
    d = {"status": status}
    if filled is not None:
        d["filledQuantity"] = str(filled)
    if avg is not None:
        d["averagePrice"] = str(avg)
    if qty is not None:
        d["quantity"] = str(qty)
    return EQ.classify_order(d)


def test_classify() -> None:
    from league_core.public_api import equities as EQ
    c = EQ.classify_order
    o = c({"status": "FILLED", "filledQuantity": "0.5", "averagePrice": "100"})
    check("FILLED with fill -> filled at averagePrice",
          o["outcome"] == "filled" and o["filled_quantity"] == 0.5 and o["average_price"] == 100.0)
    o = c({"status": "FILLED", "quantity": "0.3", "averagePrice": "10"})
    check("FILLED without filledQuantity -> ordered quantity", o["outcome"] == "filled" and o["filled_quantity"] == 0.3)
    o = c({"status": "FILLED"})
    check("FILLED with no quantity at all -> not booked (pending)", o["outcome"] == "pending" and o["filled_quantity"] == 0.0)
    for st in ("REJECTED", "CANCELLED", "EXPIRED", "QUEUED_CANCELLED", "REPLACED"):
        o = c({"status": st})
        check(f"{st} with no fill -> failed", o["outcome"] == "failed" and o["terminal"])
    o = c({"status": "CANCELLED", "filledQuantity": "0.2", "averagePrice": "5"})
    check("CANCELLED after a partial fill -> partial, terminal", o["outcome"] == "partial" and o["terminal"])
    for st in ("NEW", "PENDING_REPLACE", "PENDING_CANCEL", ""):
        o = c({"status": st})
        check(f"{st or 'missing status'} -> pending", o["outcome"] == "pending" and not o["terminal"])
    o = c({"status": "PARTIALLY_FILLED", "filledQuantity": "0.1", "averagePrice": "9"})
    check("PARTIALLY_FILLED -> partial, not terminal", o["outcome"] == "partial" and not o["terminal"])
    for bad in (None, [], "x", {"status": "FILLED", "filledQuantity": "nan"},
                {"status": "FILLED", "filledQuantity": "inf"}, {"status": "FILLED", "filledQuantity": "-1"}):
        o = c(bad)
        check(f"malformed {bad!r:.40} -> nothing booked", o["filled_quantity"] == 0.0 and o["outcome"] in ("pending", "failed"))
    o = c({"status": "FILLED", "filledQuantity": "1", "averagePrice": "inf"})
    check("non-finite averagePrice -> no price", o["average_price"] is None)


def _etf(fake: FakeLeague, held=None):
    from bots.etf_rotation_v1 import main as M
    from league_core.public_api import equities as EQ
    M.league = fake
    eq = types.SimpleNamespace(**{k: getattr(EQ, k) for k in dir(EQ) if not k.startswith("__")})
    eq.get_held_quantity = held if callable(held) else (lambda sym: held)
    eq._is_dry_run = lambda explicit: False
    M.equities = eq
    M._fetch_close = lambda sym: 100.0
    return M


def test_etf_outcomes() -> None:
    # Rejected SELL: nothing booked, row stays open.
    f = FakeLeague(); f.positions["SPY"] = {"quantity": 0.4, "entry_price": 600.0, "amount_usd": 240.0, "is_paper": False, "metadata": {}}
    M = _etf(f)
    done = M._apply_order_outcome(None, "SPY", side="SELL", order_id="o1", outcome=_outcome("REJECTED"),
                                  booked_qty=0.0, position_qty=0.4, entry_price=600.0, fallback_price=610.0,
                                  reason="t", submitted_qty=0.4, pre_trade=None, pos_metadata={})
    check("rejected SELL: not done, no trade, row open, ORDER_NOT_FILLED",
          not done and not f.trades and "SPY" in f.positions and "ORDER_NOT_FILLED" in f.events)

    # Partial SELL still working, then completes next cycle: one cumulative trade row.
    f = FakeLeague(); f.positions["SPY"] = {"quantity": 0.4, "entry_price": 600.0, "amount_usd": 240.0, "is_paper": False, "metadata": {}}
    M = _etf(f)
    M._apply_order_outcome(None, "SPY", side="SELL", order_id="o2", outcome=_outcome("PARTIALLY_FILLED", 0.1, 610),
                           booked_qty=0.0, position_qty=0.4, entry_price=600.0, fallback_price=610.0,
                           reason="t", submitted_qty=0.4, pre_trade=None, pos_metadata={})
    row = f.positions.get("SPY") or {}
    check("partial SELL: row keeps 0.3 and records the working order",
          abs((row.get("quantity") or 0) - 0.3) < 1e-9 and (row.get("metadata") or {}).get("pending_order", {}).get("order_id") == "o2")
    check("partial SELL: one trade row for 0.1", len(f.trades) == 1 and abs(f.trades[0]["quantity"] - 0.1) < 1e-9)
    eqmod = M.equities
    eqmod.get_order_outcome = lambda oid: _outcome("FILLED", 0.4, 612)
    left = M._reconcile_pending_orders(None)
    check("pending resolved next cycle: 0 unresolved, position closed", left == 0 and "SPY" not in f.positions and len(f.closed) == 1)
    check("still ONE trade row for the order, now cumulative 0.4 @ 612",
          len(f.trades) == 1 and abs(f.trades[0]["quantity"] - 0.4) < 1e-9 and f.trades[0]["price"] == 612.0)

    # Pending BUY: zero-quantity placeholder keeps the symbol held; rejection closes it.
    f = FakeLeague(); M = _etf(f)
    M._apply_order_outcome(None, "SGOV", side="BUY", order_id="b1", outcome=_outcome("NEW"),
                           booked_qty=0.0, position_qty=0.0, entry_price=None, fallback_price=100.0,
                           reason="t", submitted_qty=None, pre_trade=None, pos_metadata=None)
    check("pending BUY: placeholder row with quantity 0, no trade",
          f.positions.get("SGOV", {}).get("quantity") == 0.0 and not f.trades)
    M.equities.get_order_outcome = lambda oid: _outcome("REJECTED")
    left = M._reconcile_pending_orders(None)
    check("rejected pending BUY: placeholder closed as order_not_filled",
          left == 0 and "SGOV" not in f.positions and f.closed and f.closed[0].get("close_reason") == "order_not_filled")

    # Filled BUY books Public's quantity, not dollars / price (F7).
    f = FakeLeague(); M = _etf(f)
    done = M._apply_order_outcome(None, "SGOV", side="BUY", order_id="b2", outcome=_outcome("FILLED", 0.99123, 100.88),
                                  booked_qty=0.0, position_qty=0.0, entry_price=None, fallback_price=100.0,
                                  reason="t", submitted_qty=None, pre_trade=None, pos_metadata=None)
    check("filled BUY: booked qty = filledQuantity, price = averagePrice",
          done and abs(f.positions["SGOV"]["quantity"] - 0.99123) < 1e-12 and f.trades[0]["price"] == 100.88)

    # Ledger unreadable during reconciliation -> None (caller stops).
    f = FakeLeague(); f.ledger_ok = False; M = _etf(f)
    check("reconcile with unreadable ledger returns None", M._reconcile_pending_orders(None) is None)


def test_etf_exit_guard() -> None:
    base = {"quantity": 0.415, "entry_price": 600.0, "amount_usd": 249.0, "is_paper": False,
            "metadata": {"fill_order_ids": ["b0"]}}
    cases = [
        ("paper lot refused", dict(base, is_paper=True), 1.0, None, "PAPER_LOT_REFUSED"),
        ("unknown is_paper refused", dict(base, is_paper=None), 1.0, None, "PAPER_LOT_REFUSED"),
        ("quantity inflated 100x vs amount_usd refused", dict(base, quantity=41.5), 100.0, None, "LEDGER_INCONSISTENT"),
        ("missing amount_usd refused", dict(base, amount_usd=None), 1.0, None, "LEDGER_INCONSISTENT"),
        ("holding unreadable refused", base, None, None, "HOLDINGS_UNKNOWN"),
        ("nothing held refused", base, 0.0, None, "NOT_HELD"),
        ("held below precision refused", base, 0.000004, None, "NOT_HELD"),
        ("held less than ledger: capped to held", base, 0.2, 0.2, "SELL_CAPPED_TO_HOLDINGS"),
        ("held more than ledger: ledger quantity", base, 5.0, 0.415, None),
        ("row without a confirmed fill of the bot's own order refused (round 3d)",
         dict(base, metadata={}), 5.0, None, "LEDGER_UNCONFIRMED"),
    ]
    for name, pos, held, want, event in cases:
        f = FakeLeague(); M = _etf(f, held=held)
        got = M._live_exit_quantity(None, "SPY", pos, float(pos["quantity"]), float(pos["entry_price"]))
        ok = (got is None if want is None else got is not None and abs(got - want) < 1e-12)
        ok = ok and (event is None or event in f.events)
        check(f"exit guard: {name}", ok, f"got={got} events={f.events}")


def test_etf_ledger_read() -> None:
    from bots.etf_rotation_v1 import state as S
    orig = S.league
    S.league = types.SimpleNamespace(get_open_symbols=lambda asset_class=None: None)
    try:
        st = S.load_state(default_capital=100.0)
    finally:
        S.league = orig
    check("ETF state: failed ledger read -> ledger_unavailable", st.get("ledger_unavailable") is True and st["last_target_set"] == [])


def test_trade_count() -> None:
    from league_core import risk
    seen = {}

    class Resp:
        def __init__(self, code, cr):
            self.status_code, self.headers = code, {"Content-Range": cr}

    def fake_get(url, headers=None, timeout=None):
        seen["url"] = url
        return Resp(206, "0-0/3")

    orig = risk.requests.get
    risk.requests.get = fake_get
    try:
        n = risk._count_today_trades({"url": "http://x.invalid", "key": "k"}, "etf_rotation_v1")
    finally:
        risk.requests.get = orig
    url = seen.get("url", "")
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    check("trade count parsed from Content-Range", n == 3)
    check("trade-count timestamp is URL-encoded (no raw '+' or ':')",
          f"occurred_at=gte.{day}T00%3A00%3A00%2B00%3A00" in url and "+" not in url, url)

    # A failed count must refuse an OPEN order (fail closed), not allow it.
    os.environ.update(LEAGUE_SUPABASE_URL="http://x.invalid", LEAGUE_SUPABASE_KEY="k", LEAGUE_BOT_ID="etf_rotation_v1")
    os.environ.pop("LEAGUE_KILL", None)
    reg = {"bot_id": "etf_rotation_v1", "bot_type": "etf", "mode": "live", "status": "enabled",
           "allowed_instruments": [], "can_place_orders": True, "manual_approval_required": False,
           "max_order_usd": 110, "max_daily_trades": 3}
    o_fetch, o_count = risk._fetch_registry_row, risk._count_today_trades
    risk._fetch_registry_row = lambda cfg, bot_id: dict(reg)
    try:
        risk._count_today_trades = lambda cfg, bot_id: None
        check("failed trade count refuses BUY", risk.preflight("BUY", "SPY", 25.0) == (False, risk.REASON_TRADE_COUNT_FAILED))
        risk._count_today_trades = lambda cfg, bot_id: 2
        check("daily cap 3, 2 traded: BUY allowed", risk.preflight("BUY", "SPY", 25.0) == (True, risk.REASON_OK))
        risk._count_today_trades = lambda cfg, bot_id: 3
        check("daily cap 3, 3 traded: BUY refused", risk.preflight("BUY", "SPY", 25.0)[1] == risk.REASON_DAILY_TRADES_CAP)
    finally:
        risk._fetch_registry_row, risk._count_today_trades = o_fetch, o_count
        for k in ("LEAGUE_SUPABASE_URL", "LEAGUE_SUPABASE_KEY", "LEAGUE_BOT_ID"):
            os.environ.pop(k, None)


def test_etf_cycle() -> None:
    """run_cycle end to end with fakes: refused exits halt the rebalance and
    the run is not a success (F3); an unreadable ledger stops it (F6)."""
    from bots.etf_rotation_v1 import main as M
    from bots.etf_rotation_v1 import state as S
    px = {"SPY": 600.0, "QQQ": 520.0, "VTI": 300.0, "SCHD": 27.0, "SGOV": 100.0}

    def bars(sym, period=None):  # SPY below its average -> RISK_OFF -> SGOV
        return [{"close": (px[sym] * 1.1 if (sym == "SPY" and i < 50) else px[sym])} for i in range(60)]

    def setup(refuse: bool, ledger_ok: bool = True, mode: str = "live"):
        f = FakeLeague(); f.ledger_ok = ledger_ok
        for sym in ("SPY", "QQQ", "VTI", "SCHD"):
            q = 249.0 / px[sym]
            f.positions[sym] = {"quantity": q, "entry_price": px[sym], "amount_usd": 249.0,
                                "is_paper": False, "metadata": {"fill_order_ids": ["b0-" + sym]}}
        runs: list = []
        f.get_bot_mode = lambda bot_id=None: mode
        f.start_run = lambda *a, **k: "run-1"
        f.end_run = lambda **kw: runs.append(kw)
        f.get_max_order_usd = lambda bot_id=None: 110.0
        M_ = _etf(f, held=lambda sym: 0.0 if sym == "SGOV" else 10_000.0)
        S.league = f
        M_.get_public_bars = bars
        calls: list = []
        orders: dict = {}

        def preflight(action, symbol, amount_usd, context=None, **kw):
            calls.append((action, symbol))
            return (False, "kill_switch_global") if refuse else (True, "ok")
        M_.risk = types.SimpleNamespace(preflight=preflight)

        def sell(sym, qty, before_send=None):
            if before_send is not None and before_send("s-" + sym) is not True:
                return {"ok": False, "order_id": "s-" + sym, "error": "pending_record_not_saved"}
            orders["s-" + sym] = {"status": "FILLED", "filledQuantity": str(qty), "averagePrice": str(px[sym])}
            return {"ok": True, "order_id": "s-" + sym, "response": {}}

        def buy(sym, dollars, before_send=None):
            if before_send is not None and before_send("b-" + sym) is not True:
                return {"ok": False, "order_id": "b-" + sym, "error": "pending_record_not_saved"}
            orders["b-" + sym] = {"status": "FILLED", "filledQuantity": str(round(dollars / px[sym], 5)),
                                  "averagePrice": str(px[sym])}
            return {"ok": True, "order_id": "b-" + sym, "response": {}}
        M_.equities.place_market_sell = sell
        M_.equities.place_market_buy = buy
        M_.equities.get_order_outcome = lambda oid: M_.equities.classify_order(orders.get(oid))
        return M_, f, runs, calls

    orig = S.league
    try:
        M_, f, runs, calls = setup(refuse=True)
        st = M_.run_cycle()
        check("all exits refused: run is failed, not success", st == "failed" and runs and runs[-1]["status"] == "failed", f"{st} {runs}")
        check("all exits refused: no BUY attempted (SGOV not opened)", not any(a == "BUY" for a, _ in calls), str(calls))
        check("all exits refused: REBALANCE_HALTED logged", "REBALANCE_HALTED" in f.events)

        M_, f, runs, calls = setup(refuse=False)
        st = M_.run_cycle()
        check("all exits fill: success, old basket closed, SGOV opened",
              st == "success" and set(f.positions) == {"SGOV"} and len(f.closed) == 4, f"{st} {sorted(f.positions)}")

        M_, f, runs, calls = setup(refuse=False, ledger_ok=False)
        st = M_.run_cycle()
        check("unreadable ledger: failed, no order attempted, LEDGER_READ_FAILED",
              st == "failed" and not calls and "LEDGER_READ_FAILED" in f.events, f"{st} {calls}")

        M_, f, runs, calls = setup(refuse=False, ledger_ok=False, mode="paper")
        st = M_.run_cycle()
        check("unreadable ledger in paper mode: failed, nothing booked",
              st == "failed" and not f.trades and set(f.positions) == {"SPY", "QQQ", "VTI", "SCHD"},
              f"{st} {f.trades[:1]}")
    finally:
        S.league = orig


def test_before_send() -> None:
    """Round 3d: equities sends nothing unless before_send(order_id) is True."""
    from league_core.public_api import equities as EQ
    saved = {n: getattr(EQ, n) for n in ("_is_dry_run", "_run_pre_trade_checks", "_post_order")}
    real_acct = EQ.auth.get_account_id
    posts: list = []
    try:
        EQ._is_dry_run = lambda explicit: False
        EQ._run_pre_trade_checks = lambda *a, **k: (True, "ok", {})
        EQ._post_order = lambda payload: posts.append(payload) or {"ok": True, "order_id": payload["orderId"]}
        EQ.auth.get_account_id = lambda: "SYNTH"
        seen: list = []
        for answer in (False, None, "yes"):
            r1 = EQ.place_market_buy("SGOV", 10.0, before_send=lambda oid, a=answer: seen.append(oid) or a)
            r2 = EQ.place_market_sell("SGOV", 0.1, before_send=lambda oid, a=answer: seen.append(oid) or a)
            check(f"before_send -> {answer!r}: nothing sent, pending_record_not_saved",
                  not posts and r1.get("error") == r2.get("error") == "pending_record_not_saved",
                  f"{posts} {r1} {r2}")
        r = EQ.place_market_buy("SGOV", 10.0, before_send=lambda oid: seen.append(oid) or True)
        check("before_send -> True: sent once with the same order id it was given",
              len(posts) == 1 and posts[0]["orderId"] == seen[-1] and r["ok"], f"{posts} {seen}")
    finally:
        for n, f in saved.items():
            setattr(EQ, n, f)
        EQ.auth.get_account_id = real_acct


def main() -> int:
    print("=" * 64)
    print("order outcome / exit guard / trade count — smoke tests")
    print("=" * 64)
    for k in list(os.environ):
        if k.startswith(("LEAGUE_", "PUBLIC_SECRET", "PUBLIC_ACCOUNT")):
            os.environ.pop(k, None)
    for fn in (test_classify, test_etf_outcomes, test_etf_exit_guard, test_etf_ledger_read, test_trade_count,
               test_etf_cycle, test_before_send):
        try:
            fn()
        except Exception as e:  # noqa: BLE001
            check(f"{fn.__name__} raised", False, repr(e))
    print(f"\n{_PASS} passed, {_FAIL} failed")
    return 0 if _FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
