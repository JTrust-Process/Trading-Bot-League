"""bots/stock_momentum_v1/main.py — agent_runner entry point.

Thin wrapper around the vendored stock bot's `bot.py`. agent_runner's
scheduler imports this module and calls `run_cycle()` the same way it
does for every other bot in `bots/`.

This bot was vendored into the League repo from
`C:\\Users\\Jeremiah\\source\\Trading Bot\\Trading Bot Project\\` on
2026-06-01 as part of the GHA → Fly migration. The vendored files use
a flat layout (e.g. `from monitor import Monitor`, not a package), so
we add this directory to sys.path before importing `bot`. The vendored
code itself is intentionally NOT modified by this wrapper — it should
remain byte-identical to the original so we can spot drift later via
diff. All changes go through this wrapper or through follow-on PRs that
explicitly say what they touch in the bot itself.

History / future work:
  * Stage now: code lives here, bot still runs on GHA in the original
    repo. Fly scheduling for this bot isn't wired yet — that's the next
    PR (add a job to `agent_runner/scheduler.py`).
  * Eventually: integrate `league_core.risk.preflight()` at the order-
    placement entry points in `bot.py` so the League risk gate fires
    alongside the bot's own internal risk checks. Both must pass.
"""

from __future__ import annotations

import os
import runpy
import sys
import traceback

# Make this directory importable so the vendored bot code, which uses
# flat-layout imports like `from monitor import Monitor`, can find its
# siblings. MUST run before running `bot` below.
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
    """Run one cycle of the stock momentum bot. Returns a scheduler status:
        0 = normal completion (success)
        1 = uncaught exception (logged here for visibility)
        "warning" = completed, League status "warning"
        Steward 2.4: a League status of "failed"/"timeout", or no reported
        status at all, now returns 1 so the scheduler cannot log a failed
        cycle as successful.

    APScheduler in agent_runner.scheduler uses the return value for
    its own log line — the real status is what the bot writes to
    `bot_runs` (its own Supabase project) and to the League's `bot_runs`
    via `league_status.end_run`. We mirror the existing GHA contract
    where `python bot.py` is expected to exit 0 even on internal
    warnings, with state recorded in Supabase rather than the exit code.
    """
    # Run bot.py AS A SCRIPT, not as an import.
    #
    # CRITICAL (fixed 2026-08-03). This previously did `import bot;
    # bot.main()`. But bot.py's cleanup — monitor.end_run(),
    # league_status.end_run(), notify_run_end() — lives inside its
    # `if __name__ == "__main__":` block, NOT inside main(). Importing the
    # module sets __name__ to "bot", so that entire try/finally never ran.
    #
    # start_run() IS inside main(), so every cycle opened a bot_runs row and
    # never closed it. From the 2026-07-24 migration until this fix, every
    # stock cycle left an orphaned status='running' row in BOTH Supabase
    # projects, sent no "Bot Cycle Complete" Discord notice, and wrote no
    # final heartbeat carrying the run outcome. Nothing errored — the job
    # logged "✓ job done" every time.
    #
    # runpy with run_name="__main__" executes the guard, which is exactly
    # what GitHub Actions did with `python bot.py`. Same approach already
    # used by bots/crypto_ema_atr_v1/main.py.
    seen, restore = _observe_league_end_status("league_status")
    try:
        runpy.run_module("bot", run_name="__main__")
        return _outcome(0, seen, "stock_momentum_v1")
    except SystemExit as e:
        # bot.py re-raises after its finally; exit 0 is a clean run.
        code = 0 if e.code is None or (isinstance(e.code, int) and e.code == 0) else 1
        return _outcome(code, seen, "stock_momentum_v1")
    except Exception as e:  # noqa: BLE001
        # bot.py's own finally has already closed out both run rows by the
        # time an exception reaches here. Surface it for the Fly logs.
        print(f"[stock_momentum_v1] cycle crashed: {e!r}")
        traceback.print_exc()
        return 1
    finally:
        restore()


if __name__ == "__main__":
    result = run_cycle()
    sys.exit(0 if result == "warning" else result)
