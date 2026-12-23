"""
league_core/_account_guard_smoke.py — every bot trades only its explicitly
pinned, expected Public account (round 3, 2026-12-23).

Hermetic. Checks select_trading_account (identical in league_core auth, the
stock bot and the crypto bot) on one matrix, and the three resolvers refuse
instead of falling back to the first account.

Run:  python -B -m league_core._account_guard_smoke
"""
from __future__ import annotations

import inspect
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for p in (_ROOT, os.path.join(_ROOT, "bots", "stock_momentum_v1"),
          os.path.join(_ROOT, "bots", "crypto_ema_atr_v1")):
    if p not in sys.path:
        sys.path.insert(0, p)

_PASS = 0
_FAIL = 0


def check(name, cond, detail=""):
    global _PASS, _FAIL
    if cond:
        _PASS += 1
        print(f"  PASS  {name}")
    else:
        _FAIL += 1
        print(f"  FAIL  {name}  {detail}")


B1 = {"accountId": "B1", "accountType": "BROKERAGE"}
B2 = {"accountId": "B2", "accountType": "BROKERAGE"}  # run by another app
B3 = {"accountId": "B3", "accountType": "BROKERAGE"}
HY = {"accountId": "HY", "accountType": "HIGH_YIELD"}
ALL = [B2, B1, B3, HY]  # first listed is the one no bot may touch

CASES = [
    ("unset pin, several accounts", ALL, "", "B2", None),
    ("unset pin, one account", [B1], "", "", None),
    ("pin not in list", ALL, "ZZ", "B2", None),
    ("pin listed as no-bot", ALL, "B2", "B2", None),
    ("account list unreadable", None, "B1", "B2", None),
    ("several accounts, no-bot list unset", ALL, "B1", "", None),
    ("pin is not a brokerage account", ALL, "HY", "B2", None),
    ("pin ok", ALL, "B1", "B2", "B1"),
    ("pin ok, second bot's own account", ALL, "B3", "B2,HY", "B3"),
    ("single account, pinned, no list needed", [B1], "B1", "", "B1"),
]


def main() -> int:
    print("=" * 64)
    print("account guard — explicit, expected account only")
    print("=" * 64)
    from league_core.public_api import auth
    import bot as stock
    from crypto_bot.exchange import public_api as crypto
    impls = {"league_core": auth.select_trading_account,
             "stock": stock.select_trading_account,
             "crypto": crypto.select_trading_account}
    for name, accts, pin, nobot, want in CASES:
        for impl, f in impls.items():
            got, why = f(accts, pin, nobot)
            check(f"{impl}: {name} -> {want}", got == want and (want or why), f"{got} {why}")
    srcs = {k: inspect.getsource(v) for k, v in impls.items()}
    check("the three copies are identical", len(set(srcs.values())) == 1)

    # league_core resolver: refuses, never accounts[0].
    saved = {k: os.environ.get(k) for k in ("PUBLIC_ACCOUNT_ID", "PUBLIC_ACCOUNT_IDS_NO_BOT",
                                            "PUBLIC_ACCOUNT_ID_SKIP_VALIDATION")}
    for k in saved:
        os.environ.pop(k, None)
    orig = auth.fetch_accounts
    auth.fetch_accounts = lambda: list(ALL)
    auth.reset_caches()
    check("league_core: unset pin -> None (no first-account fallback)", auth.get_account_id() is None)
    os.environ["PUBLIC_ACCOUNT_ID"] = "B1"
    os.environ["PUBLIC_ACCOUNT_IDS_NO_BOT"] = "B2"
    check("league_core: pinned B1 -> B1", auth.get_account_id(force_refresh=True) == "B1")
    auth.fetch_accounts = lambda: None
    auth.reset_caches()
    check("league_core: list unreadable -> None (pin not trusted blindly)", auth.get_account_id() is None)
    os.environ["PUBLIC_ACCOUNT_ID"] = "B3"
    auth.fetch_accounts = lambda: list(ALL)
    check("league_core: cache is per pinned id (B1 cached, B3 asked) -> B3", auth.get_account_id() == "B3")
    os.environ["PUBLIC_ACCOUNT_ID"] = "B2"
    os.environ["PUBLIC_ACCOUNT_ID_SKIP_VALIDATION"] = "1"
    auth.reset_caches()
    check("league_core: skip-validation still refuses a no-bot account", auth.get_account_id() is None)
    os.environ["PUBLIC_ACCOUNT_ID"] = ""
    check("league_core: skip-validation still needs a pin", auth.get_account_id() is None)
    auth.fetch_accounts = orig
    auth.reset_caches()

    # crypto resolver
    os.environ.pop("PUBLIC_ACCOUNT_ID_SKIP_VALIDATION", None)
    crypto.get_accounts = lambda: {"accounts": list(ALL)}
    for pin, ok in (("", False), ("B2", False), ("B1", True)):
        os.environ["PUBLIC_ACCOUNT_ID"] = pin
        crypto._account_id_cache["account_id"] = None
        try:
            got = crypto.get_primary_account_id()
        except RuntimeError:
            got = None
        check(f"crypto resolver pin={pin or 'unset'} -> {'B1' if ok else 'refused'}",
              got == ("B1" if ok else None), str(got))
    crypto._account_id_cache["account_id"] = None

    # stock resolver: source no longer holds a fallback
    src = inspect.getsource(stock.PublicClient.get_account_id)
    check("stock resolver: no accounts[0] / sole-brokerage fallback",
          "= accounts[0]" not in src and '= "sole-brokerage"' not in src
          and "select_trading_account(" in src)

    for k, v in saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    print(f"\n{_PASS} passed, {_FAIL} failed")
    return 0 if _FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
