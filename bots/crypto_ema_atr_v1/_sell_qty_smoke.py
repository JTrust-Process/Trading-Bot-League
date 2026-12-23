"""
bots/crypto_ema_atr_v1/_sell_qty_smoke.py — the Crypto bot sells only the
quantity its own record says it bought (round 3, 2026-12-23).

Hermetic: no network, no credentials. Broker, Supabase and Discord calls are
replaced by in-memory fakes.

Run:  python -B -m bots.crypto_ema_atr_v1._sell_qty_smoke
"""
from __future__ import annotations

import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
os.environ["CRYPTO_DRY_RUN"] = "0"
os.environ.setdefault("DRY_RUN", "0")

_PASS = 0
_FAIL = 0
SAVED: list = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global _PASS, _FAIL
    if cond:
        _PASS += 1
        print(f"  PASS  {name}")
    else:
        _FAIL += 1
        print(f"  FAIL  {name}  {detail}")


class Broker:
    """Account holding `hold`; a SELL fills `fill_frac` of what was asked.
    mode: "ok" answers normally; "timeout" accepts (and fills) the order but
    the answer is lost; "new" leaves the order working; "refuse" answers 400;
    "lost" never reaches Public (network error, no order)."""
    def __init__(self, hold, fill_frac=1.0, holding_unknown=False, after_unknown=False, mode="ok"):
        self.hold, self.fill_frac = hold, fill_frac
        self.holding_unknown, self.after_unknown = holding_unknown, after_unknown
        self.mode = mode
        self.sells, self.orders, self.reads = [], {}, 0

    def qty(self, _acct, _sym):
        self.reads += 1
        if self.holding_unknown or (self.after_unknown and self.reads > 1):
            return None
        return self.hold if self.hold > 0 else None

    def sell(self, _acct, _sym, q, client_order_id=None):
        import requests
        q = float(q)
        if self.mode == "refuse":
            raise RuntimeError("HTTP 400 from synthetic\nResponse body: no")
        if self.mode == "lost":
            raise requests.ConnectionError("synthetic: never reached Public")
        self.sells.append(q)
        oid = client_order_id or f"o{len(self.sells)}"
        if self.mode == "new":
            self.orders[oid] = {"status": "NEW", "filledQuantity": "0", "_q": q}
            return {"orderId": oid}
        f = round(q * self.fill_frac, 8)
        self.hold = round(self.hold - f, 8)
        self.orders[oid] = {"status": "FILLED" if self.fill_frac == 1.0 else "CANCELLED",
                            "averagePrice": "60000", "filledQuantity": str(f)}
        if self.mode == "timeout":
            raise requests.ReadTimeout("synthetic: answer lost")
        return {"orderId": oid}

    def fill_working(self):
        for o in self.orders.values():
            if o["status"] == "NEW":
                o.update(status="FILLED", filledQuantity=str(o["_q"]), averagePrice="60000")
                self.hold = round(self.hold - o["_q"], 8)

    def get(self, _acct, oid):
        if oid not in self.orders:
            raise RuntimeError("HTTP 404 from synthetic")
        return self.orders[oid]


def make(T, broker, recorded):
    T.get_crypto_position_quantity = broker.qty
    T.place_order_sell = broker.sell
    T.get_order = broker.get
    T.time.sleep = lambda s: None
    T.get_order = broker.get
    T.save_state = lambda st: SAVED.append(__import__("copy").deepcopy(st))
    tr = T.Trader({"positions": {"BTC": {"entry": 62000.0, "usd_amount": recorded * 62000.0,
                                         "size_estimate": recorded, "stop_loss": 61000.0,
                                         "take_profit": 66000.0, "buy_order_id": "b0",
                                         "filled_qty": recorded}}, "capital": 0.0})
    tr._dry_run = False
    tr._account_id = "SYNTH-ACCT"
    return tr


def main() -> int:
    print("=" * 64)
    print("crypto_ema_atr_v1 — sell only the bot's recorded quantity")
    print("=" * 64)
    from crypto_bot.execution import trader as T
    T.discord = type("D", (), {"notify_error": staticmethod(lambda *a, **k: None),
                               "notify_sell": staticmethod(lambda *a, **k: None),
                               "notify_buy": staticmethod(lambda *a, **k: None)})
    T.supabase_logger = type("S", (), {"log_trade": staticmethod(lambda *a, **k: None),
                                       "trade_recorded": staticmethod(lambda oid: False)})
    T.record_win = T.record_loss = T.record_exit = lambda *a, **k: None

    b = Broker(hold=0.012)  # bot 0.004 + owner 0.008
    tr = make(T, b, 0.004)
    tr.sell("BTC", 60000.0, "STOP_LOSS")
    check("mixed holding: sells the bot's 0.004, not the account's 0.012",
          b.sells == [0.004] and abs(b.hold - 0.008) < 1e-12 and "BTC" not in tr.positions,
          f"{b.sells} hold={b.hold} pos={tr.positions}")

    b = Broker(hold=0.012, fill_frac=0.5)
    tr = make(T, b, 0.004)
    tr.sell("BTC", 60000.0, "STOP_LOSS")
    pos = tr.positions.get("BTC", {})
    check("partial fill: the bot still owns 0.002 by its record (owner's crypto is not a remainder)",
          abs(pos.get("size_estimate", 0) - 0.002) < 1e-12, f"{pos}")
    tr.sell("BTC", 60000.0, "STOP_LOSS")
    check("next exit sells only the bot's remaining 0.002", abs(b.sells[1] - 0.002) < 1e-12, f"{b.sells}")

    b = Broker(hold=0.0, holding_unknown=True)
    tr = make(T, b, 0.004)
    tr.sell("BTC", 60000.0, "STOP_LOSS")
    check("account holding unknown: no sell, position kept", b.sells == [] and "BTC" in tr.positions)

    b = Broker(hold=0.0039755)  # record was an estimate, slightly high
    tr = make(T, b, 0.004)
    tr.sell("BTC", 60000.0, "STOP_LOSS")
    check("record slightly above holding: sells the holding, position closed, no dust left",
          b.sells == [0.0039755] and "BTC" not in tr.positions, f"{b.sells} {tr.positions}")

    b = Broker(hold=0.004, after_unknown=True)
    tr = make(T, b, 0.004)
    tr.sell("BTC", 60000.0, "STOP_LOSS")
    check("filled, post-trade read fails: closed from Public's filled quantity",
          b.sells == [0.004] and "BTC" not in tr.positions)

    # Round 3b (reviewer N2): an unresolved SELL is looked up, never resent.
    alerts = []
    T.discord.notify_error = staticmethod(lambda title, *a, **k: alerts.append(title))
    b = Broker(hold=0.012, mode="timeout")
    tr = make(T, b, 0.004)
    tr.sell("BTC", 60000.0, "STOP_LOSS")
    if "BTC" in tr.positions:
        tr.sell("BTC", 60000.0, "STOP_LOSS")
    check("C1 filled but answer lost: booked from Public's status, closed, not resent",
          b.sells == [0.004] and abs(b.hold - 0.008) < 1e-12 and "BTC" not in tr.positions,
          f"{b.sells} hold={b.hold} {tr.positions}")

    b = Broker(hold=0.012, mode="new")
    tr = make(T, b, 0.004)
    for _ in range(3):
        tr.sell("BTC", 60000.0, "STOP_LOSS")
    check("C2 still working: one SELL over three runs, kept pending",
          b.sells == [0.004] and tr.has_pending_sell("BTC"), f"{b.sells}")
    b.fill_working()
    tr.resolve_pending_sell("BTC", 60000.0)
    check("C2 then fills: booked once, closed, owner's 0.008 untouched",
          "BTC" not in tr.positions and abs(b.hold - 0.008) < 1e-12, f"{b.hold} {tr.positions}")

    b = Broker(hold=0.012, mode="refuse")
    tr = make(T, b, 0.004)
    tr.sell("BTC", 60000.0, "STOP_LOSS")
    check("definite 4xx refusal: nothing pending, position kept for a later exit",
          not tr.has_pending_sell("BTC") and "BTC" in tr.positions)

    b = Broker(hold=0.012, mode="lost")
    tr = make(T, b, 0.004)
    alerts.clear()
    for _ in range(4):
        tr.sell("BTC", 60000.0, "STOP_LOSS")
    check("never reached Public: not resent; STUCK alert after 3 failed lookups",
          b.sells == [] and tr.has_pending_sell("BTC") and "SELL BTC STUCK" in alerts,
          f"{alerts} {tr.positions['BTC'].get('pending_sell')}")

    # Round 3c (P1): the pending SELL is saved before the POST. A process that
    # dies right after the POST restarts from the saved state and looks the
    # order up instead of selling again.
    b = Broker(hold=0.012, mode="new")
    tr = make(T, b, 0.004)
    SAVED.clear()
    real_get = b.get
    def crash(*a, **k):
        raise SystemExit("process killed after the POST")
    T.get_order = crash
    try:
        tr.sell("BTC", 60000.0, "STOP_LOSS")
    except SystemExit:
        pass
    T.get_order = real_get
    check("pending SELL saved before the POST", bool(SAVED) and
          SAVED[-1]["positions"]["BTC"].get("pending_sell", {}).get("order_id") in b.orders, str(SAVED[-1:]))
    restarted = T.Trader(__import__("copy").deepcopy(SAVED[-1]))
    restarted._dry_run = False
    restarted._account_id = "SYNTH-ACCT"
    for _ in range(2):
        restarted.sell("BTC", 60000.0, "STOP_LOSS")
    check("after a restart mid-sale: no second SELL", b.sells == [0.004], f"{b.sells}")
    b.fill_working()
    restarted.resolve_pending_sell("BTC", 60000.0)
    check("after a restart mid-sale: booked once, owner's 0.008 kept",
          "BTC" not in restarted.positions and abs(b.hold - 0.008) < 1e-12)
    def bad_save(st):
        raise OSError("disk full")
    T.save_state = bad_save
    b = Broker(hold=0.012)
    tr = make(T, b, 0.004)
    T.save_state = bad_save
    tr.sell("BTC", 60000.0, "STOP_LOSS")
    check("state cannot be saved: nothing sent, no pending", b.sells == [] and not tr.has_pending_sell("BTC"))

    T.save_state = lambda st: SAVED.append(__import__("copy").deepcopy(st))
    eng = open(os.path.join(_HERE, "crypto_bot", "core", "engine.py")).read()
    loop = eng[eng.index("for symbol in symbols:", eng.index("def run(")):]
    i_pb = loop.find("if trader.has_pending_buy(symbol):\n                trader.resolve_pending_buy(symbol, price)\n                continue")
    check("N6 engine looks up a pending BUY first (before exits and any new BUY)",
          0 < i_pb < loop.find("trader.check_exit(") and i_pb < loop.find("trader.buy("))
    round3d(T)
    random_sequences(T)

    print(f"\n{_PASS} passed, {_FAIL} failed")
    return 0 if _FAIL == 0 else 1


class World:
    """Public for the random and round 3d tests: one BTC holding for the whole
    account (the owner's coins and the bot's), orders by client id. Each
    order's fate is chosen when it is sent: fill, partial, reject, new
    (working), lost (never reached Public), timeout (filled, answer lost)."""
    def __init__(self, rng=None):
        import random as _r
        self.rng = rng or _r.Random(0)
        self.hold = 0.0
        self.owner = 0.0
        self.orders: dict = {}
        self.posts: list = []
        self.log: list = []          # crypto_trades order ids
        self.next_fate = None
        self.log_unreadable = False

    def fate(self):
        if self.next_fate:
            f, self.next_fate = self.next_fate, None
            return f
        return self.rng.choice(["fill", "fill", "partial", "reject", "new", "lost", "timeout", "refuse"])

    def _post(self, side, oid, qty=None, amount=None):
        import requests
        f = self.fate()
        if f == "refuse":
            raise RuntimeError("HTTP 400 from synthetic\nResponse body: no")
        if f == "lost":
            raise requests.ConnectionError("synthetic: never reached Public")
        self.posts.append((side, oid))
        q = qty if qty is not None else round(amount / 60000.0, 8)
        o = {"_side": side, "_q": q}
        self.orders[oid] = o
        if f == "reject":
            o.update(status="REJECTED", filledQuantity="0")
        elif f == "new":
            o.update(status="NEW", filledQuantity="0")
        else:
            got = q if f in ("fill", "timeout") else round(q * 0.5, 8)
            if side == "SELL":
                got = min(got, self.hold)
            self._apply(o, got, "FILLED" if f in ("fill", "timeout") else "CANCELLED")
        if f == "timeout":
            raise requests.ReadTimeout("synthetic: answer lost")
        return {"orderId": oid}

    def _apply(self, o, got, status):
        o.update(status=status, filledQuantity=str(got), averagePrice="60000")
        self.hold = round(self.hold + (got if o["_side"] == "BUY" else -got), 8)

    def buy(self, _acct, _sym, amount, client_order_id=None, **_k):
        return self._post("BUY", client_order_id, amount=amount)

    def sell(self, _acct, _sym, q, client_order_id=None, **_k):
        return self._post("SELL", client_order_id, qty=float(q))

    def qty(self, _acct, _sym):
        return self.hold if self.hold > 0 else None

    def get(self, _acct, oid):
        if oid not in self.orders:
            raise RuntimeError("HTTP 404 from synthetic")
        return {k: v for k, v in self.orders[oid].items() if not k.startswith("_")}

    def settle(self):
        """Public finishes working orders: fill, partly fill or cancel."""
        for o in self.orders.values():
            if o.get("status") == "NEW":
                c = self.rng.choice(["fill", "partial", "cancel", "stay"])
                if c == "stay":
                    continue
                q = o["_q"] if c == "fill" else (round(o["_q"] * 0.5, 8) if c == "partial" else 0.0)
                if o["_side"] == "SELL":
                    q = min(q, self.hold)
                self._apply(o, q, "FILLED" if c == "fill" else "CANCELLED")

    def bot_net(self):
        net = 0.0
        for o in self.orders.values():
            f = float(o.get("filledQuantity") or 0)
            net += f if o["_side"] == "BUY" else -f
        return round(net, 8)


def wire(T, w, saved):
    import copy
    T.get_crypto_position_quantity = w.qty
    T.place_order_sell = w.sell
    T.place_order_buy = w.buy
    T.get_order = w.get
    T.get_cash_buying_power = lambda _a: 1e9
    T.get_min_buying_power_buffer = lambda: 0.0
    T.compute_stop_levels = lambda sym, entry, rid: (entry * 0.98, entry * 1.05, "FIXED")
    T.time.sleep = lambda s: None

    def save(st):
        saved.append(copy.deepcopy(st))
        return True
    T.save_state = save

    def log_trade(sym, side, price, size, pnl=0.0, reason="", run_id=None, order_id=None):
        w.log.append(order_id)

    def recorded(oid):
        return None if w.log_unreadable else (oid in w.log)
    T.supabase_logger = type("S", (), {"log_trade": staticmethod(log_trade),
                                       "trade_recorded": staticmethod(recorded)})


def trader(T, state):
    tr = T.Trader(state)
    tr._dry_run = False
    tr._account_id = "SYNTH-ACCT"
    return tr


def round3d(T):
    import copy
    print("\n-- round 3d: a BUY counts only what Public filled for the bot's order")
    saved: list = []
    for fate, want_pos, label in (("reject", None, "REJECTED"), ("refuse", None, "refused (400)")):
        w = World(); wire(T, w, saved); w.next_fate = fate
        tr = trader(T, {"positions": {}, "capital": 0.0})
        tr.buy("BTC", 60000.0, 250.0)
        check(f"N6 BUY {label}: no position, nothing pending, nothing logged",
              "BTC" not in tr.positions and not tr.has_pending_buy("BTC") and not w.log,
              f"{tr.positions} {tr.state.get('pending_buys')}")
    # D3: the owner buys after the rejected BUY; the stop-loss sells nothing.
    w = World(); wire(T, w, saved); w.next_fate = "reject"
    tr = trader(T, {"positions": {}, "capital": 0.0})
    tr.buy("BTC", 60000.0, 250.0)
    w.hold = w.owner = 0.008
    tr.sell("BTC", 50000.0, "STOP_LOSS")
    check("N6 D3 owner buys after a rejected BUY: nothing of the owner's is sold",
          abs(w.hold - 0.008) < 1e-12 and not [p for p in w.posts if p[0] == "SELL"])

    w = World(); wire(T, w, saved); w.next_fate = "partial"
    tr = trader(T, {"positions": {}, "capital": 0.0})
    tr.buy("BTC", 60000.0, 250.0)
    q = tr.positions.get("BTC", {}).get("size_estimate")
    check("N6 BUY partly filled then cancelled: position = the filled part only",
          q is not None and abs(q - round(round(250.0 / 60000, 8) * 0.5, 8)) < 1e-12, f"{tr.positions}")

    w = World(); wire(T, w, saved); w.next_fate = "new"
    tr = trader(T, {"positions": {}, "capital": 0.0})
    tr.buy("BTC", 60000.0, 250.0)
    tr.buy("BTC", 60000.0, 250.0)
    check("N6 BUY still working: no position, kept pending, never bought twice",
          "BTC" not in tr.positions and tr.has_pending_buy("BTC") and len(w.posts) == 1)
    for o in w.orders.values():
        w._apply(o, o["_q"], "FILLED")
    tr.resolve_pending_buy("BTC", 60000.0)
    check("N6 working BUY fills later: position = Public's filled quantity, logged once",
          abs(tr.positions["BTC"]["size_estimate"] - round(250.0 / 60000, 8)) < 1e-12
          and tr.positions["BTC"]["buy_order_id"] in w.orders and len(w.log) == 1)

    w = World(); wire(T, w, saved); w.next_fate = "lost"
    tr = trader(T, {"positions": {}, "capital": 0.0})
    for _ in range(4):
        if tr.has_pending_buy("BTC"):
            tr.resolve_pending_buy("BTC", 60000.0)
        else:
            tr.buy("BTC", 60000.0, 250.0)
    check("N6 BUY answer lost and Public never saw it: not re-bought, still pending (escalates)",
          not w.posts and tr.has_pending_buy("BTC") and "BTC" not in tr.positions)

    w = World(); wire(T, w, saved); w.next_fate = "timeout"
    tr = trader(T, {"positions": {}, "capital": 0.0})
    tr.buy("BTC", 60000.0, 250.0)
    check("N6 BUY filled but answer lost: booked from Public's status, once",
          "BTC" in tr.positions and len(w.posts) == 1 and len(w.log) == 1)

    # Saved before sending: a restart right after the POST looks the order up.
    w = World(); saved.clear(); wire(T, w, saved); w.next_fate = "fill"
    tr = trader(T, {"positions": {}, "capital": 0.0})
    T.get_order = lambda *a: (_ for _ in ()).throw(SystemExit("killed after the POST"))
    try:
        tr.buy("BTC", 60000.0, 250.0)
    except SystemExit:
        pass
    T.get_order = w.get
    st = copy.deepcopy(saved[-1])
    check("N6 pending BUY saved (file and mirror) before the POST",
          (st.get("pending_buys") or {}).get("BTC", {}).get("order_id") in w.orders)
    tr2 = trader(T, st)
    tr2.resolve_pending_buy("BTC", 60000.0)
    tr2.buy("BTC", 60000.0, 250.0)
    check("N6 restart mid-buy: booked once from the lookup, never bought again",
          "BTC" in tr2.positions and len(w.posts) == 1 and len(w.log) == 1)

    w = World(); wire(T, w, saved)
    T.save_state = lambda st: False   # file written, mirror not
    tr = trader(T, {"positions": {}, "capital": 0.0})
    tr.buy("BTC", 60000.0, 250.0)
    check("mirror cannot be written: BUY not sent", not w.posts and not tr.has_pending_buy("BTC"))
    w.hold = 0.01
    tr.positions["BTC"] = {"entry": 60000.0, "usd_amount": 60.0, "size_estimate": 0.001,
                           "stop_loss": 59000.0, "take_profit": 66000.0,
                           "buy_order_id": "b1", "filled_qty": 0.001}
    tr.sell("BTC", 50000.0, "STOP_LOSS")
    check("mirror cannot be written: SELL not sent", not w.posts and not tr.has_pending_sell("BTC"))
    wire(T, w, saved)

    # The one ownership check every live sell passes.
    for extra, label in (({}, "no confirmed BUY fill (older record)"),
                         ({"dry_run": True, "buy_order_id": "b1", "filled_qty": 0.004},
                          "opened by a dry run")):
        w = World(); wire(T, w, saved); w.hold = 0.012
        tr = trader(T, {"positions": {"BTC": {"entry": 62000.0, "usd_amount": 248.0,
                                              "size_estimate": 0.004, "stop_loss": 61000.0,
                                              "take_profit": 66000.0, **extra}}, "capital": 0.0})
        tr.sell("BTC", 50000.0, "STOP_LOSS")
        check(f"live SELL refused: {label}", not w.posts and abs(w.hold - 0.012) < 1e-12)

    # Recovered SELL whose booking was lost from state: not logged twice.
    w = World(); saved.clear(); wire(T, w, saved); w.hold = 0.012; w.next_fate = "fill"
    tr = trader(T, {"positions": {"BTC": {"entry": 62000.0, "usd_amount": 248.0,
                                          "size_estimate": 0.004, "stop_loss": 61000.0,
                                          "take_profit": 66000.0, "buy_order_id": "b0",
                                          "filled_qty": 0.004}}, "capital": 0.0})
    tr.sell("BTC", 50000.0, "STOP_LOSS")
    stale = copy.deepcopy(saved[-1])  # end-of-run save lost: pre-POST copy
    tr2 = trader(T, stale)
    w.log_unreadable = True
    tr2.sell("BTC", 50000.0, "STOP_LOSS")
    check("recovered SELL, trade log unreadable: kept pending, nothing logged, nothing sent",
          tr2.has_pending_sell("BTC") and len(w.log) == 1 and len(w.posts) == 1)
    w.log_unreadable = False
    tr2.sell("BTC", 50000.0, "STOP_LOSS")
    check("recovered SELL already logged: closed, not logged again, no second order",
          "BTC" not in tr2.positions and len(w.log) == 1 and len(w.posts) == 1
          and abs(w.hold - 0.008) < 1e-12)


def random_sequences(T, seeds: int = 300, steps: int = 40) -> None:
    """Random runs of bot BUYs and SELLs with every answer Public can give,
    late fills, restarts from either copy of state, and the owner's own
    buys. The owner's coins are never sold, no order is booked twice, and
    the bot never records more than Public filled for it."""
    import copy, random
    print(f"\n-- random sequences ({seeds} x {steps} steps)")
    bad = []
    for seed in range(seeds):
        rng = random.Random(seed)
        w = World(rng)
        saved: list = []
        wire(T, w, saved)
        tr = trader(T, {"positions": {}, "capital": 0.0, "pending_buys": {}})
        for step in range(steps):
            a = rng.random()
            if a < 0.10:
                q = round(rng.choice([0.002, 0.005, 0.008]), 8)
                w.owner = round(w.owner + q, 8); w.hold = round(w.hold + q, 8)
            elif a < 0.22:
                w.settle()
            elif a < 0.32:
                # restart: the end-of-run save either reached the mirror or not
                st = copy.deepcopy(tr.state) if rng.random() < 0.5 or not saved else copy.deepcopy(saved[-1])
                tr = trader(T, st)
            else:
                w.log_unreadable = rng.random() < 0.1
                if tr.has_pending_buy("BTC"):
                    tr.resolve_pending_buy("BTC", 60000.0)
                elif tr.has_pending_sell("BTC"):
                    tr.resolve_pending_sell("BTC", 60000.0)
                elif "BTC" in tr.positions:
                    tr.sell("BTC", 50000.0, "STOP_LOSS")
                else:
                    tr.buy("BTC", 60000.0, rng.choice([120.0, 250.0, 300.0]))
                w.log_unreadable = False
            net = w.bot_net()
            pos = tr.positions.get("BTC") or {}
            rec = float(pos.get("size_estimate") or 0)
            ps = pos.get("pending_sell")
            if ps:  # an older copy of state: its sale is still to be looked up and booked
                rec -= float(w.orders.get(ps["order_id"], {}).get("filledQuantity") or 0)
            ids = [i for i in w.log if i]
            why = None
            if w.hold < w.owner - 1e-9:
                why = f"owner's coins sold: hold {w.hold} < owner {w.owner}"
            elif net < -1e-9:
                why = f"bot sold more than it bought: net {net}"
            elif rec > net + 1e-9:
                why = f"bot records {rec} but Public filled only {net} for it"
            elif len(ids) != len(set(ids)):
                why = f"an order was logged twice: {ids}"
            if why:
                bad.append(f"seed {seed} step {step}: {why}")
                break
    check(f"random sequences: owner's coins never sold, nothing booked twice, records <= fills "
          f"({seeds} seeds)", not bad, "; ".join(bad[:3]))


if __name__ == "__main__":
    sys.exit(main())
