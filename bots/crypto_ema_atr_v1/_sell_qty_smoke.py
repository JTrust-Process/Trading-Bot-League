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


def check(name: str, cond: bool, detail: str = "") -> None:
    global _PASS, _FAIL
    if cond:
        _PASS += 1
        print(f"  PASS  {name}")
    else:
        _FAIL += 1
        print(f"  FAIL  {name}  {detail}")


class Broker:
    """Account holding `hold`; a SELL fills `fill_frac` of what was asked."""
    def __init__(self, hold, fill_frac=1.0, holding_unknown=False, after_unknown=False):
        self.hold, self.fill_frac = hold, fill_frac
        self.holding_unknown, self.after_unknown = holding_unknown, after_unknown
        self.sells, self.orders, self.reads = [], {}, 0

    def qty(self, _acct, _sym):
        self.reads += 1
        if self.holding_unknown or (self.after_unknown and self.reads > 1):
            return None
        return self.hold if self.hold > 0 else None

    def sell(self, _acct, _sym, q):
        q = float(q)
        self.sells.append(q)
        f = round(q * self.fill_frac, 8)
        self.hold = round(self.hold - f, 8)
        oid = f"o{len(self.sells)}"
        self.orders[oid] = {"status": "FILLED" if self.fill_frac == 1.0 else "CANCELLED",
                            "averagePrice": "60000", "filledQuantity": str(f)}
        return {"orderId": oid}

    def get(self, _acct, oid):
        return self.orders[oid]


def make(T, broker, recorded):
    T.get_crypto_position_quantity = broker.qty
    T.place_order_sell = broker.sell
    T.get_order = broker.get
    T.time.sleep = lambda s: None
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

    print(f"\n{_PASS} passed, {_FAIL} failed")
    return 0 if _FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
