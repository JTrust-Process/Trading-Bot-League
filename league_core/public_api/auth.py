"""league_core.public_api.auth — Public.com token exchange + account resolution.

Single source of truth for two pieces of state every Public-touching League
bot needs:

  * Access token. Exchanged from `PUBLIC_SECRET` via Public's auth service.
    Cached in-process; refreshed before expiry.
  * Account ID. Resolved from `PUBLIC_ACCOUNT_ID` (preferred — explicit
    pin) or by fetching the accounts list and picking the first one. Cached
    in-process.

Design notes:
  * Same auth flow that the live stock bot already uses successfully against
    Public's production API (see `Trading Bot/Trading Bot Project/bot.py`,
    class PublicClient.get_account_id / auth headers). We deliberately
    match the wire format so this client is compatible with what Public
    already accepts from your other bots.
  * Module-level caches. agent_runner is single-process/serial so a module
    cache is fine. NOT thread-safe — if a future scheduler runs jobs
    concurrently, replace these with a per-call cache or a lock.
  * Lazy env reads (call time, not import time) — same pattern as the rest
    of league_core.
  * NEVER raises. Returns None on any failure. Callers must check.
"""

from __future__ import annotations

import os
import time
from typing import Any, Optional

try:
    import requests
except ImportError:  # pragma: no cover
    requests = None  # type: ignore[assignment]


# ── Endpoints ───────────────────────────────────────────────────────────────

AUTH_URL    = "https://api.public.com/userapiauthservice/personal/access-tokens"
ACCOUNT_URL = "https://api.public.com/userapigateway/trading/account"

DEFAULT_TIMEOUT = 15.0


# ── In-process caches ──────────────────────────────────────────────────────

_token_cache: dict[str, Any] = {"token": None, "expires_at": 0.0}
_account_cache: dict[str, Any] = {"account_id": None}


# ── Helpers ─────────────────────────────────────────────────────────────────

def _print(msg: str) -> None:
    print(f"[public_auth] {msg}", flush=True)


def _redacted(resp) -> str:
    try:
        body = (resp.text or "")[:200].replace("\n", " ")
    except Exception:  # noqa: BLE001
        body = "<unreadable>"
    return f"status={resp.status_code} body[:200]={body!r}"


# ── Token ───────────────────────────────────────────────────────────────────

def get_access_token(
    *,
    secret: Optional[str] = None,
    validity_minutes: int = 60,
    force_refresh: bool = False,
) -> Optional[str]:
    """Fetch (and cache) an access token. None on failure.

    Reads PUBLIC_SECRET from env unless `secret` is passed explicitly. The
    cached token is reused while it's still valid (with a 2-minute safety
    margin) unless `force_refresh=True`.

    Caller pattern: get_access_token() once at the top of a placement,
    pass the result into auth_headers(), proceed. On 401, call again with
    force_refresh=True and retry once — see equities.place_* for the
    canonical retry-once pattern.
    """
    if requests is None:
        _print("requests not installed; cannot authenticate")
        return None

    if secret is None:
        secret = os.getenv("PUBLIC_SECRET", "")
    if not secret:
        _print("PUBLIC_SECRET not set; cannot authenticate")
        return None

    now = time.time()
    if (not force_refresh
            and _token_cache.get("token")
            and now < float(_token_cache.get("expires_at") or 0.0)):
        return str(_token_cache["token"])

    try:
        resp = requests.post(
            AUTH_URL,
            headers={"Content-Type": "application/json"},
            json={"secret": secret, "validityInMinutes": int(validity_minutes)},
            timeout=DEFAULT_TIMEOUT,
        )
    except requests.RequestException as e:
        _print(f"auth request failed: {e}")
        return None

    if resp.status_code != 200:
        _print(f"auth failed {_redacted(resp)}")
        return None

    try:
        data = resp.json()
    except ValueError:
        _print(f"auth returned non-JSON {_redacted(resp)}")
        return None

    token = data.get("accessToken")
    if not token:
        _print(f"auth missing accessToken (keys={list(data.keys())})")
        return None

    _token_cache["token"] = token
    # Subtract a 2-minute safety margin so we refresh BEFORE Public expires.
    _token_cache["expires_at"] = now + max(60.0, (validity_minutes - 2) * 60.0)
    return str(token)


def auth_headers(*, force_refresh: bool = False) -> Optional[dict[str, str]]:
    """Convenience: returns headers ready for any authenticated request.
    None if a token can't be obtained."""
    token = get_access_token(force_refresh=force_refresh)
    if token is None:
        return None
    return {"Authorization": f"Bearer {token}"}


# ── Account ID ──────────────────────────────────────────────────────────────

def _mask(v: Any) -> str:
    s = str(v or "")
    return s[:4] + "..." + s[-4:] if len(s) > 8 else (s or "?")


def fetch_accounts() -> Optional[list[dict[str, Any]]]:
    """GET the account list. None on any failure (network, non-200, bad
    shape). Distinguishable from [] which would mean 'no accounts'."""
    if requests is None:
        return None
    headers = auth_headers()
    if headers is None:
        return None
    try:
        resp = requests.get(ACCOUNT_URL, headers=headers, timeout=DEFAULT_TIMEOUT)
    except requests.RequestException as e:
        _print(f"account list request failed: {e}")
        return None
    if resp.status_code != 200:
        _print(f"account list failed {_redacted(resp)}")
        return None
    try:
        data = resp.json()
    except ValueError:
        _print(f"account list returned non-JSON {_redacted(resp)}")
        return None
    accounts = data.get("accounts") if isinstance(data, dict) else None
    if not isinstance(accounts, list):
        _print(f"account list unexpected shape (keys={list((data or {}).keys())})")
        return None
    return [a for a in accounts if isinstance(a, dict)]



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


def get_account_id(*, force_refresh: bool = False) -> Optional[str]:
    """The brokerage accountId for trading calls, or None (refuse).

    Round 3 (2026-12-23): select_trading_account decides; there is no
    fallback to the first account, and an unreadable account list now
    refuses instead of trusting the pin. The cache is keyed by the pinned
    id, so a bot with its own account in the same process never reuses
    another bot's id.

    PUBLIC_ACCOUNT_ID_SKIP_VALIDATION=1 (hermetic tests) skips the account
    list only; the pin must still be set and not in PUBLIC_ACCOUNT_IDS_NO_BOT.
    """
    pinned = (os.getenv("PUBLIC_ACCOUNT_ID") or "").strip()
    no_bot = os.getenv("PUBLIC_ACCOUNT_IDS_NO_BOT") or ""
    if not force_refresh and pinned and _account_cache.get(pinned):
        return pinned
    skip_validation = (
        (os.getenv("PUBLIC_ACCOUNT_ID_SKIP_VALIDATION") or "").strip().lower()
        in {"1", "true", "yes", "on"}
    )
    if skip_validation:
        acc, why = select_trading_account([{"accountId": pinned}] if pinned else [],
                                          pinned, no_bot)
        if acc:
            _print(f"account id {_mask(pinned)} pinned; account list check SKIPPED")
    else:
        acc, why = select_trading_account(fetch_accounts(), pinned, no_bot)
    if not acc:
        _print(f"REFUSING to trade: {why}.")
        return None
    _account_cache[pinned] = True
    return acc


def reset_caches() -> None:
    """Clear token + account_id caches. Useful for tests; not normally
    called in production."""
    _token_cache["token"] = None
    _token_cache["expires_at"] = 0.0
    _account_cache.clear()


__all__ = [
    "AUTH_URL",
    "ACCOUNT_URL",
    "get_access_token",
    "auth_headers",
    "fetch_accounts",
    "get_account_id",
    "select_trading_account",
    "reset_caches",
]
