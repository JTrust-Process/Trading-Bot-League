"""bots/crypto_ema_atr_v1/main.py — agent_runner entry point.

Thin wrapper around the vendored crypto bot's entry script (`_entry.py`,
originally `main.py` in the source repo — renamed on vendor to avoid
colliding with this wrapper). agent_runner's scheduler imports this
module and calls `run_cycle()` the same way it does for every other
bot in `bots/`.

The vendored crypto entry is script-style — all its logic lives inside
its `if __name__ == "__main__":` block, with no reusable `def main()`.
Rather than modify the vendored code to expose a callable, this wrapper
uses `runpy.run_module(..., run_name="__main__")` to execute it as if
it were being run as a script. The vendored code stays byte-identical
to the original so we can diff-check for drift later.

The vendored `crypto_bot/` package is at the same directory level as
`_entry.py` so its imports (`from crypto_bot.core.engine import run`,
etc.) resolve without any refactor — we just add this directory to
sys.path.

History: vendored from
`C:\\Users\\Jeremiah\\source\\Crypto_Trading_Project\\Crypto_Trading_Bot\\`
on 2026-06-01 as part of the GHA → Fly migration. See README.md.
"""

from __future__ import annotations

import os
import runpy
import sys
import traceback

# Add this directory to sys.path so BOTH `_entry` (the renamed original
# main.py) AND the `crypto_bot` package resolve as top-level imports.
# MUST run before runpy.run_module below.
_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)


def _observe_league_end_status(module_name: str):
    """Record the status the vendored script reports to its League adapter.

    The vendored code stays byte-identical: this wraps the adapter module's
    end_run attribute for the duration of one cycle and restores it after.
    Returns (statuses, restore)."""
    import importlib
    mod = importlib.import_module(module_name)
    original = mod.end_run
    seen: list = []

    def end_run(*args, **kwargs):
        seen.append(kwargs.get("status", args[1] if len(args) > 1 else "success"))
        return original(*args, **kwargs)

    mod.end_run = end_run

    def restore() -> None:
        mod.end_run = original

    return seen, restore


def _outcome(code: int, seen: list, bot_id: str):
    """Map the script exit and the reported League status to the scheduler
    contract: 0 = success, "warning" = completed with warnings, 1 = failed.
    A run that never reported a status is treated as failed, never success."""
    if code:
        return 1
    status = seen[-1] if seen else None
    if status == "success":
        return 0
    if status == "warning":
        return "warning"
    print(f"[{bot_id}] cycle reported status={status!r}; returning failure")
    return 1


def run_cycle():
    """Run one cycle of the crypto EMA+ATR bot. Returns:
        0 = normal completion (or a caller-friendly SystemExit(0))
        1 = uncaught exception (logged here for visibility)
        "warning" = completed, League status "warning"
        Steward 2.4: a League status of "failed"/"timeout", or no reported
        status at all, now returns 1 so the scheduler cannot log a failed
        cycle as successful.

    Executes the vendored entry script via runpy — its
    `if __name__ == "__main__":` block runs top-to-bottom, calling
    `crypto_bot.core.engine.run(monitor, run_id)` inside a try/finally
    that handles Monitor + league_status cleanup on its own.
    """
    seen, restore = _observe_league_end_status("crypto_bot.league.league_status")
    try:
        runpy.run_module("_entry", run_name="__main__")
        return _outcome(0, seen, "crypto_ema_atr_v1")
    except SystemExit as e:
        code = 0 if e.code is None or (isinstance(e.code, int) and e.code == 0) else 1
        return _outcome(code, seen, "crypto_ema_atr_v1")
    except Exception as e:  # noqa: BLE001
        # The vendored code's try/finally already handles Monitor +
        # league_status cleanup before the exception reaches us. We just
        # surface the failure to APScheduler's log line and return
        # non-zero so the run is visibly failed.
        print(f"[crypto_ema_atr_v1] cycle crashed: {e!r}")
        traceback.print_exc()
        return 1
    finally:
        restore()


if __name__ == "__main__":
    result = run_cycle()
    sys.exit(0 if result == "warning" else result)
