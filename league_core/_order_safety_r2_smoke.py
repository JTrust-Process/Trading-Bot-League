"""
league_core/_order_safety_r2_smoke.py — regression tests for the independent
re-check of 2026-12-23 (findings R1, R4, R5, R6 on the ETF bot).

Hermetic: no network, no credentials. The League ledger and the broker are
in-memory fakes; each test drives bots.etf_rotation_v1.main.run_cycle over
several "hourly" cycles.

Covers:
  * R1  no repeated SGOV buys: failed position writes, failed trade writes,
        a BUY whose POST timed out after Public accepted it, an unreadable
        holding; failed writes never report success
  * R4  one failed row read during reconciliation never resubmits a working
        order; upsert never inserts a second open row after a failed read
  * R5  a working order Public cannot find is escalated (ORDER_STUCK, run
        failed) after a bounded number of lookups or hours, never resubmitted
  * R6  a dry-run row is never sold by a real live order

Run:  python -B -m league_core._order_safety_r2_smoke   (exit 0 = all pass)
"""
from __future__ import annotations

import os
import sys
import types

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


PX = {"SPY": 600.0, "QQQ": 520.0, "VTI": 300.0, "SCHD": 27.0, "SGOV": 100.0}


class Ledger:
    """bot_positions / bot_trades / bot_events with switchable outages."""

    def __init__(self):
        self.positions: dict[str, dict] = {}
        self.trades: list[dict] = []
        self.events: list[str] = []
        self.closed: list[dict] = []
        self.runs: list[dict] = []
        self.list_ok = True          # get_open_symbols / get_open_positions
        self.row_read_ok = True      # per-symbol read
        self.pos_write_ok = True
        self.trade_write_ok = True
        self.fail_next_row_reads = 0  # one-off outage of the next N row reads

    def _config(self):
        return {"url": "http://fake.invalid", "key": "k", "bot_id": "etf_rotation_v1"}

    def get_bot_mode(self, bot_id=None):
        return "live"

    def start_run(self, *a, **k):
        return "run"

    def end_run(self, **kw):
        self.runs.append(kw)

    def get_max_order_usd(self, bot_id=None):
        return 110.0

    def get_open_symbols(self, asset_class=None):
        return sorted(self.positions) if self.list_ok else None

    def get_open_positions(self, asset_class=None):
        if not self.list_ok:
            return None
        return [dict(p, symbol=s, id=s) for s, p in sorted(self.positions.items())]

    def read_open_position(self, symbol, cfg=None):
        if self.fail_next_row_reads > 0:
            self.fail_next_row_reads -= 1
            return False, None
        if not self.row_read_ok:
            return False, None
        p = self.positions.get(symbol)
        return True, (dict(p, id=symbol) if p else None)

    def _get_open_position(self, cfg, symbol):
        return self.read_open_position(symbol)[1]

    def log_event(self, event_type, **kw):
        self.events.append(event_type)

    def log_trade(self, symbol, side, asset_class, **kw):
        if not self.trade_write_ok:
            return False
        oid = kw.get("order_id")
        if oid and any(t.get("order_id") == oid for t in self.trades):
            return False
        self.trades.append(dict(kw, symbol=symbol, side=side))
        return True

    def update_trade_fill(self, order_id, **kw):
        if not self.trade_write_ok:
            return False
        for t in self.trades:
            if t.get("order_id") == order_id:
                t.update({k: v for k, v in kw.items() if k != "metadata"})
                return True
        return False

    def upsert_position(self, symbol, asset_class, **kw):
        if not self.pos_write_ok or not self.row_read_ok:
            return False
        row = self.positions.setdefault(symbol, {"is_paper": bool(kw.get("is_paper"))})
        for k in ("quantity", "entry_price", "amount_usd"):
            row[k] = kw.get(k)
        row["metadata"] = kw.get("metadata") or {}
        return True

    def close_position(self, symbol, **kw):
        if not self.pos_write_ok or not self.row_read_ok:
            return False
        row = self.positions.pop(symbol, None)
        if row is not None:
            self.closed.append(dict(row, **kw))
        return True


class Broker:
    """Orders, holdings and outages. after: status a new order reaches."""

    def __init__(self, hold=None, after="FILLED"):
        self.hold = dict(hold or {})
        self.after = after
        self.orders: dict[str, dict] = {}
        self.posts: list[tuple] = []
        self.post_timeout = False     # Public accepts, our POST sees a timeout
        self.lookup_404 = False       # GET /order never finds anything
        self.holding_unknown = False
        self.die_after_post = False   # round 3d: the run dies right after the POST
        self.refuse = False           # round 3d: Public answers 400
        self.on_post = None           # called after an order reaches Public
        self.n = 0

    def _new(self, side, sym, qty, before_send=None):
        self.n += 1
        oid = f"{side[0].lower()}{self.n}-{sym}"
        if before_send is not None and before_send(oid) is not True:
            return {"ok": False, "order_id": oid, "error": "pending_record_not_saved",
                    "status_code": None}
        die, self.die_after_post = self.die_after_post, False
        if self.refuse:
            return {"ok": False, "order_id": oid, "error": "http_400", "status_code": 400}
        st = self.after
        f = qty if st == "FILLED" else 0.0
        if st == "PARTIAL":  # round 3d: part fills, then Public cancels the rest
            st, f = "CANCELLED", round(qty * 0.5, 5)
        if side == "SELL":
            f = min(f, self.hold.get(sym, 0.0))
        self.orders[oid] = {"status": st, "quantity": str(qty), "_sym": sym, "_side": side}
        if f:
            self.orders[oid].update(filledQuantity=str(f), averagePrice=str(PX[sym]))
            self.hold[sym] = round(self.hold.get(sym, 0.0) + (f if side == "BUY" else -f), 10)
        self.posts.append((side, sym, round(qty, 5)))
        if self.on_post:
            self.on_post()
        if die:
            raise SystemExit("process killed after the POST")
        if self.post_timeout:
            return {"ok": False, "order_id": oid, "error": "network_error: timeout",
                    "status_code": None, "submission_unknown": True}
        return {"ok": True, "order_id": oid, "response": {}}

    def fill_all(self):
        for o in self.orders.values():
            if o["status"] in ("NEW", "PARTIALLY_FILLED"):
                q = float(o["quantity"]); f = float(o.get("filledQuantity") or 0)
                o.update(status="FILLED", filledQuantity=str(q), averagePrice=str(PX[o["_sym"]]))
                self.hold[o["_sym"]] = round(self.hold.get(o["_sym"], 0.0)
                                             + ((q - f) if o["_side"] == "BUY" else -(q - f)), 10)

    def outcome(self, oid):
        from league_core.public_api import equities as EQ
        if self.lookup_404:
            return EQ.classify_order(None)
        return EQ.classify_order({k: v for k, v in (self.orders.get(oid) or {}).items()
                                  if not k.startswith("_")} or None)


def world(ledger: Ledger, broker: Broker, regime: str = "risk_off", dry_run: bool = False):
    from bots.etf_rotation_v1 import main as M
    from bots.etf_rotation_v1 import state as S
    from league_core.public_api import equities as EQ
    M.league = ledger
    S.league = ledger
    eq = types.SimpleNamespace(**{k: getattr(EQ, k) for k in dir(EQ) if not k.startswith("__")})
    eq._is_dry_run = lambda explicit: dry_run
    eq.get_held_quantity = lambda sym: None if broker.holding_unknown else broker.hold.get(sym, 0.0)
    eq.place_market_buy = lambda sym, dollars, before_send=None: broker._new(
        "BUY", sym, round(dollars / PX[sym], 5), before_send)
    eq.place_market_sell = lambda sym, qty, before_send=None: broker._new(
        "SELL", sym, float(qty), before_send)
    eq.get_order_outcome = broker.outcome
    M.equities = eq
    M._fetch_close = lambda sym: PX[sym]
    mode = {"v": regime}

    def bars(sym, period=None):
        off = mode["v"] == "risk_off"
        return [{"close": (PX[sym] * 1.1 if (sym == "SPY" and i < 50 and off) else PX[sym])}
                for i in range(60)]
    M.get_public_bars = bars
    M.risk = types.SimpleNamespace(preflight=lambda action, symbol, amount_usd, context=None, **k: (True, "ok"))
    return M, mode


def lots(ledger: Ledger, broker: Broker, usd: float = 100.0, **extra):
    for sym in ("SPY", "QQQ", "VTI", "SCHD"):
        q = round(usd / PX[sym], 8)
        ledger.positions[sym] = dict({"quantity": q, "entry_price": PX[sym], "amount_usd": usd,
                                      "is_paper": False,
                                      "metadata": {"fill_order_ids": ["b0-" + sym]}}, **extra)
        broker.hold[sym] = q


def buys(broker: Broker, sym: str = "SGOV") -> int:
    return sum(1 for side, s, _ in broker.posts if side == "BUY" and s == sym)


# ── R1 ──────────────────────────────────────────────────────────────────────

def test_r1_position_writes_fail() -> None:
    L, B = Ledger(), Broker()
    M, _ = world(L, B)
    # Round 3d: the pre-send record is written; writes fail from the POST on.
    B.on_post = lambda: setattr(L, "pos_write_ok", False)
    st = [M.run_cycle() for _ in range(4)]
    check("R1 position writes fail: SGOV bought once in 4 hourly cycles", buys(B) == 1, f"{B.posts}")
    check("R1 position writes fail: no cycle reports success", "success" not in st, str(st))
    # Round 3d: the order's pre-send record stays on the row, so later
    # cycles look the order up (and fail to write) instead of reaching the
    # holdings guard; either way nothing is bought again.
    check("R1 position writes fail: LEDGER_WRITE_FAILED logged",
          "LEDGER_WRITE_FAILED" in L.events, str(L.events))


def test_r1_all_writes_fail() -> None:
    L, B = Ledger(), Broker()
    M, _ = world(L, B)
    B.on_post = lambda: (setattr(L, "pos_write_ok", False), setattr(L, "trade_write_ok", False))
    st = [M.run_cycle() for _ in range(7)]
    check("R1 position and trade writes fail: SGOV bought once in 7 cycles", buys(B) == 1, f"{B.posts}")
    check("R1 position and trade writes fail: never success", "success" not in st, str(st))


def test_r1_post_timeout() -> None:
    # Public accepts and fills, our POST times out: found by lookup, booked once.
    L, B = Ledger(), Broker()
    M, _ = world(L, B)
    B.post_timeout = True
    st = [M.run_cycle() for _ in range(3)]
    check("R1 BUY timeout, Public filled it: bought once in 3 cycles", buys(B) == 1, f"{B.posts}")
    check("R1 BUY timeout, Public filled it: booked from the lookup",
          abs(float((L.positions.get("SGOV") or {}).get("quantity") or 0) - 1.1) < 1e-9
          and len(L.trades) == 1 and "ORDER_SUBMISSION_UNKNOWN" in L.events, f"{L.positions} {L.trades}")
    check("R1 BUY timeout, Public filled it: first run not failed", st[0] in ("success", "warning"), str(st))

    # Public accepted, the order is still working and lookups fail: kept pending.
    L, B = Ledger(), Broker(after="NEW")
    M, _ = world(L, B)
    B.post_timeout = True; B.lookup_404 = True
    st = [M.run_cycle() for _ in range(3)]
    pend = ((L.positions.get("SGOV") or {}).get("metadata") or {}).get("pending_order") or {}
    check("R1 BUY timeout, order not visible: recorded as pending, no rebuy in 3 cycles",
          buys(B) == 1 and pend.get("side") == "BUY", f"{B.posts} {L.positions}")
    check("R1 BUY timeout, order not visible: no cycle reports success", "success" not in st, str(st))


def test_r1_holding_guard() -> None:
    L, B = Ledger(), Broker(hold={"SGOV": 2.0})
    M, _ = world(L, B)
    st = M.run_cycle()
    check("R1 account already holds untracked SGOV: BUY refused, run failed",
          buys(B) == 0 and st == "failed" and "HOLDING_UNTRACKED" in L.events, f"{st} {L.events}")
    L, B = Ledger(), Broker()
    M, _ = world(L, B)
    B.holding_unknown = True
    st = M.run_cycle()
    check("R1 holding unreadable: BUY refused, run failed",
          buys(B) == 0 and st == "failed" and "HOLDINGS_UNKNOWN" in L.events, f"{st} {L.events}")
    L, B = Ledger(), Broker()
    M, _ = world(L, B)
    st = M.run_cycle()
    check("R1 clean account: SGOV bought once, success", buys(B) == 1 and st == "success", f"{st} {B.posts}")
    st = M.run_cycle()
    check("R1 clean account: next cycle holds, no rebuy", buys(B) == 1 and st == "success", f"{st} {B.posts}")


# ── R4 ──────────────────────────────────────────────────────────────────────

def sells(broker: Broker) -> int:
    return sum(1 for side, _, _ in broker.posts if side == "SELL")


def test_r4_row_read_fails() -> None:
    L, B = Ledger(), Broker(after="NEW")
    lots(L, B)
    M, _ = world(L, B)
    M.run_cycle()
    check("R4 setup: four exits submitted and still working", sells(B) == 4
          and all((p.get("metadata") or {}).get("pending_order") for p in L.positions.values()), f"{B.posts}")
    L.fail_next_row_reads = 4      # a brief outage: the next four row reads fail
    st = M.run_cycle()
    check("R4 brief row-read outage next cycle: no SELL resubmitted, run not success",
          sells(B) == 4 and st in ("failed", "warning"),
          f"{st} {B.posts}")
    L.fail_next_row_reads = 0
    L.row_read_ok = True; L.list_ok = False
    st = M.run_cycle()
    check("R4 list read fails: no SELL resubmitted, run failed", sells(B) == 4 and st == "failed", f"{st} {B.posts}")
    L.list_ok = True
    B.fill_all()
    st = M.run_cycle()
    check("R4 reads recover and orders filled: rows closed once, no extra SELL",
          sells(B) == 4 and len(L.closed) == 4, f"{st} {B.posts} {L.closed}")


def test_r4_exit_row_unreadable() -> None:
    L, B = Ledger(), Broker()
    lots(L, B)
    M, _ = world(L, B)
    L.row_read_ok = False
    st = M.run_cycle()
    check("R4/F6 exit row unreadable: no order at all, LEDGER_READ_FAILED, failed",
          not B.posts and st == "failed" and "LEDGER_READ_FAILED" in L.events, f"{st} {B.posts} {L.events}")


# ── R5 ──────────────────────────────────────────────────────────────────────

def test_r5_stuck_lookup() -> None:
    L, B = Ledger(), Broker(after="NEW")
    lots(L, B)
    M, _ = world(L, B)
    M.run_cycle()
    B.lookup_404 = True                     # Public can no longer find the orders
    st = [M.run_cycle() for _ in range(4)]
    check("R5 lookups keep failing: nothing resubmitted over 4 more cycles", sells(B) == 4, f"{B.posts}")
    check("R5 lookups keep failing: warning first, then failed once the limit (3) is reached",
          st[:2] == ["warning", "warning"] and st[2:] == ["failed", "failed"], str(st))
    check("R5 lookups keep failing: ORDER_STUCK logged for each order", L.events.count("ORDER_STUCK") >= 4,
          str(L.events.count("ORDER_STUCK")))
    B.lookup_404 = False
    B.fill_all()
    st = M.run_cycle()
    check("R5 lookup recovers and the orders filled: rows closed, run not stuck",
          len(L.closed) == 4 and "SGOV" in L.positions and sells(B) == 4, f"{st} {L.closed}")


def test_r5_stuck_by_age() -> None:
    L, B = Ledger(), Broker(after="NEW")
    lots(L, B)
    M, _ = world(L, B)
    M.run_cycle()
    st = M.run_cycle()
    check("R5 order working, found, under 72 hours: warning", st == "warning", st)
    for p in L.positions.values():
        p["metadata"]["pending_order"]["since"] = "2026-01-01T00:00:00+00:00"
    st = M.run_cycle()
    check("R5 order working for more than 72 hours: failed with ORDER_STUCK, not resubmitted",
          st == "failed" and "ORDER_STUCK" in L.events and sells(B) == 4, f"{st} {B.posts}")


# ── R6 ──────────────────────────────────────────────────────────────────────

def test_r6_dry_run_lot() -> None:
    L, B = Ledger(), Broker()
    lots(L, B, metadata={"dry_run": True})
    M, _ = world(L, B)
    st = M.run_cycle()
    check("R6 dry-run rows, real live exit: no SELL, DRY_RUN_LOT_REFUSED, failed",
          not B.posts and st == "failed" and "DRY_RUN_LOT_REFUSED" in L.events, f"{st} {B.posts} {L.events}")
    L, B = Ledger(), Broker()
    lots(L, B, metadata={"dry_run": True})
    M, _ = world(L, B, dry_run=True)
    st = M.run_cycle()
    check("R6 dry-run rows, dry-run cycle: unchanged (simulated exit allowed)",
          "DRY_RUN_LOT_REFUSED" not in L.events, f"{st} {L.events}")


# ── Plumbing behind R1 / R4 (status.py, equities.py) ───────────────────────

class _Resp:
    def __init__(self, code, body=None):
        self.status_code, self._b, self.text = code, body, str(body)

    def json(self):
        if self._b is None:
            raise ValueError("no json")
        return self._b


def test_plumbing() -> None:
    import requests as _rq
    from league_core import status as ST
    from league_core.public_api import equities as EQ, auth as AU
    env = dict(LEAGUE_SUPABASE_URL="http://x.invalid", LEAGUE_SUPABASE_KEY="k", LEAGUE_BOT_ID="etf_rotation_v1")
    os.environ.update(env)
    o_post, o_get, o_patch = ST.requests.post, ST.requests.get, ST.requests.patch
    calls: list = []
    try:
        ST.requests.post = lambda *a, **k: _Resp(503)
        check("log_trade reports a failed insert", ST.log_trade("SGOV", "BUY", "etf", quantity=1.0) is False)
        ST.requests.post = lambda *a, **k: _Resp(201)
        check("log_trade reports a written insert", ST.log_trade("SGOV", "BUY", "etf", quantity=1.0) is True)

        def boom(*a, **k):
            raise _rq.ConnectionError("read outage")
        ST.requests.get = boom
        ST.requests.post = lambda *a, **k: calls.append("POST") or _Resp(201)
        ok = ST.upsert_position("SGOV", "etf", status="open", quantity=1.0)
        check("upsert_position: failed row read -> False and no second open row inserted",
              ok is False and "POST" not in calls, f"{ok} {calls}")
        check("close_position: failed row read -> False", ST.close_position("SGOV") is False)
        check("read_open_position: failed read is (False, None), not 'no row'",
              ST.read_open_position("SGOV") == (False, None))
        ST.requests.get = lambda *a, **k: _Resp(200, [])
        check("read_open_position: no row is (True, None)", ST.read_open_position("SGOV") == (True, None))
        check("get_open_positions: read failure is None, not []",
              (setattr(ST.requests, "get", boom) or ST.get_open_positions("etf")) is None)
    finally:
        ST.requests.post, ST.requests.get, ST.requests.patch = o_post, o_get, o_patch
        for k in env:
            os.environ.pop(k, None)

    o_post, o_acct, o_hdr = EQ.requests.post, AU.get_account_id, AU.auth_headers
    try:
        AU.get_account_id = lambda **k: "SYNTH"
        AU.auth_headers = lambda **k: {"Authorization": "Bearer t"}
        payload = {"orderId": "o-1"}

        def timeout(*a, **k):
            raise _rq.ReadTimeout("synthetic")
        for name, fn, want in [("timeout", timeout, True),
                               ("HTTP 503", lambda *a, **k: _Resp(503), True),
                               ("HTTP 400 (refused)", lambda *a, **k: _Resp(400), False),
                               ("200 non-JSON", lambda *a, **k: _Resp(200), True)]:
            EQ.requests.post = fn
            r = EQ._post_order(dict(payload))
            check(f"POST {name}: submission_unknown={want}", r["ok"] is False and r.get("submission_unknown") is want
                  and r["order_id"] == "o-1", str(r))
    finally:
        EQ.requests.post, AU.get_account_id, AU.auth_headers = o_post, o_acct, o_hdr


def test_r1_dry_run_row_not_ledger() -> None:
    L, B = Ledger(), Broker(hold={"SGOV": 1.1})
    L.positions["SGOV"] = {"quantity": 1.1, "entry_price": 100.0, "amount_usd": 110.0, "is_paper": False,
                           "metadata": {"dry_run": True}}
    M, _ = world(L, B)
    ok = M._buy_holdings_guard(None, "SGOV")
    check("R1 guard: a dry-run row does not account for real shares held", ok is False
          and "HOLDING_UNTRACKED" in L.events, str(L.events))
    L.positions["SGOV"]["metadata"] = {}
    check("R1 guard: a live row matching the holding allows the BUY", M._buy_holdings_guard(None, "SGOV") is True)


def test_r1_reconcile_write_fails() -> None:
    L, B = Ledger(), Broker(after="NEW")
    lots(L, B)
    M, _ = world(L, B)
    M.run_cycle()
    B.fill_all()
    L.pos_write_ok = False
    n = len(L.events)
    st = M.run_cycle()
    check("R1 reconciliation cannot record fills: cycle failed and stops before trading",
          st == "failed" and "REGIME_CHECK" not in L.events[n:] and sells(B) == 4 and buys(B) == 0,
          f"{st} {L.events[n:]}")


TESTS = [test_r1_position_writes_fail, test_r1_all_writes_fail, test_r1_post_timeout,
         test_r1_holding_guard, test_r4_row_read_fails, test_r4_exit_row_unreadable,
         test_r5_stuck_lookup, test_r5_stuck_by_age, test_r6_dry_run_lot, test_plumbing,
         test_r1_dry_run_row_not_ledger, test_r1_reconcile_write_fails]


def test_r3d_saved_before_send() -> None:
    """Round 3d: each live ETF order is on its bot_positions row before the
    POST, so a run that dies after the POST resends nothing."""
    L, B = Ledger(), Broker(after="NEW")
    M, _ = world(L, B)
    seen = []
    B.on_post = lambda: seen.append(
        ((L.positions.get("SGOV") or {}).get("metadata") or {}).get("pending_order", {}).get("order_id"))
    B.die_after_post = True
    try:
        M.run_cycle()
    except SystemExit:
        pass
    check("3d BUY recorded on its row before the POST", seen and seen[0] in B.orders, f"{seen} {L.positions}")
    B.on_post = None
    st = [M.run_cycle() for _ in range(3)]
    check("3d run died after the POST: no second BUY in 3 more cycles, order looked up",
          buys(B) == 1, f"{B.posts}")
    B.fill_all()
    M.run_cycle()
    row = L.positions.get("SGOV") or {}
    check("3d it fills later: row = Public's fill, marked with the bot's order id, no rebuy",
          buys(B) == 1 and float(row.get("quantity") or 0) > 0
          and (row.get("metadata") or {}).get("fill_order_ids") == [seen[0]], f"{row}")

    L, B = Ledger(), Broker()
    M, _ = world(L, B)
    L.pos_write_ok = False
    st = M.run_cycle()
    check("3d record cannot be saved: nothing sent, ORDER_NOT_SENT, not success",
          not B.posts and "ORDER_NOT_SENT" in L.events and st != "success", f"{B.posts} {st}")

    L, B = Ledger(), Broker()
    M, _ = world(L, B)
    B.refuse = True
    M.run_cycle()
    pend = ((L.positions.get("SGOV") or {}).get("metadata") or {}).get("pending_order")
    check("3d refused by Public: pre-send record removed (no phantom lookup)",
          not pend and not (L.positions.get("SGOV") or {}).get("quantity"), f"{L.positions}")

    L, B = Ledger(), Broker()
    lots(L, B, metadata={})  # rows from before round 3d: no confirmed fill
    M, _ = world(L, B, regime="risk_off")
    st = M.run_cycle()
    check("3d rows without a confirmed fill of the bot's own order: no SELL, LEDGER_UNCONFIRMED",
          not [p for p in B.posts if p[0] == "SELL"] and "LEDGER_UNCONFIRMED" in L.events, f"{B.posts}")


TESTS.append(test_r3d_saved_before_send)


STATS: dict = {}
TOTAL = [0, 0]


def test_r3d_random_sequences(seeds: int = 200, cycles: int = 30) -> None:
    """Random hourly cycles: regime flips, every answer Public can give
    (filled, partial, rejected, working, lost answer, the run dying right
    after the POST), ledger read/write outages, late fills and the owner's
    own purchases of the same ETFs. The owner's shares are never sold, the
    bot never sells more than it bought, a row never records more than the
    bot's fills, and no order is booked twice."""
    import random
    bad = []
    syms = ("SPY", "QQQ", "VTI", "SCHD", "SGOV")
    for seed in range(seeds):
        rng = random.Random(seed)
        L, B = Ledger(), Broker()
        M, mode = world(L, B)

        def bars(sym, period=None, _m=mode):
            k = {"risk_off": 1.1, "risk_on": 0.9}[_m["v"]]
            return [{"close": (PX[sym] * k if (sym == "SPY" and i < 50) else PX[sym])}
                    for i in range(60)]
        M.get_public_bars = bars
        owner = {s: 0.0 for s in syms}
        TOTAL[1] = 0
        STATS["_n"] = 0
        for c in range(cycles):
            if rng.random() < 0.12:
                s_ = rng.choice(syms); q = rng.choice([0.5, 1.0, 3.0])
                owner[s_] += q; B.hold[s_] = round(B.hold.get(s_, 0.0) + q, 10)
            if rng.random() < 0.5:
                B.fill_all()
            mode["v"] = rng.choice(["risk_off", "risk_on"])
            B.after = rng.choice(["FILLED", "FILLED", "NEW", "REJECTED", "PARTIAL"])
            B.post_timeout = rng.random() < 0.15
            B.die_after_post = rng.random() < 0.1
            B.lookup_404 = rng.random() < 0.1
            L.list_ok = rng.random() > 0.05
            L.row_read_ok = rng.random() > 0.05
            L.pos_write_ok = rng.random() > 0.08
            L.trade_write_ok = rng.random() > 0.08
            try:
                M.run_cycle()
            except SystemExit:
                pass
            TOTAL[0] = TOTAL[0] - TOTAL[1] + len(B.orders); TOTAL[1] = len(B.orders)
            STATS["sells"] = STATS.get("sells", 0) + sum(1 for p in B.posts[STATS.get("_n", 0):] if p[0] == "SELL")
            STATS["_n"] = len(B.posts)
            L.list_ok = L.row_read_ok = L.pos_write_ok = L.trade_write_ok = True
            B.post_timeout = B.die_after_post = B.lookup_404 = False
            why = None
            for s_ in syms:
                net = 0.0
                for o in B.orders.values():
                    if o["_sym"] == s_:
                        f = float(o.get("filledQuantity") or 0)
                        net += f if o["_side"] == "BUY" else -f
                row = L.positions.get(s_) or {}
                meta = row.get("metadata") or {}
                rec = float(row.get("quantity") or 0) if meta.get("fill_order_ids") else 0.0
                pend = meta.get("pending_order") or {}
                if pend.get("side") == "SELL":
                    rec -= float((B.orders.get(pend.get("order_id")) or {}).get("filledQuantity") or 0) \
                        - float(pend.get("booked_qty") or 0)
                if B.hold.get(s_, 0.0) < owner[s_] - 1e-9:
                    why = f"{s_}: owner's shares sold (hold {B.hold.get(s_)} < owner {owner[s_]})"
                elif net < -1e-9:
                    why = f"{s_}: bot sold more than it bought ({net})"
                elif rec > net + 1e-6:
                    why = f"{s_}: row records {rec} but the bot's fills net {net}"
                if why:
                    break
            ids = [t.get("order_id") for t in L.trades if t.get("order_id")]
            if not why and len(ids) != len(set(ids)):
                why = f"an order booked twice: {ids}"
            if why:
                bad.append(f"seed {seed} cycle {c}: {why}")
                break
    STATS["etf_random_orders"] = TOTAL[0]
    check(f"3d random cycles: owner's shares never sold, sells <= buys, rows <= fills, "
          f"no double booking ({seeds} seeds x {cycles} cycles, {TOTAL[0]} orders, {STATS.get('sells', 0)} sells)", not bad, "; ".join(bad[:3]))


TESTS.append(test_r3d_random_sequences)


def main() -> int:
    print("=" * 64)
    print("independent re-check R1-R6 (ETF) — smoke tests")
    print("=" * 64)
    for k in list(os.environ):
        if k.startswith(("LEAGUE_", "PUBLIC_SECRET", "PUBLIC_ACCOUNT")):
            os.environ.pop(k, None)
    for fn in TESTS:
        try:
            fn()
        except Exception as e:  # noqa: BLE001
            import traceback
            traceback.print_exc()
            check(f"{fn.__name__} raised", False, repr(e))
    print(f"\n{_PASS} passed, {_FAIL} failed")
    return 0 if _FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
