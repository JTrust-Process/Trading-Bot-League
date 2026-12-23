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
                                         "take_profit": 66000.0}}, "capital": 0.0})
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
    T.supabase_logger = type("S", (), {"log_trade": staticmethod(lambda *a, **k: None)})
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

    print(f"\n{_PASS} passed, {_FAIL} failed")
    return 0 if _FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
