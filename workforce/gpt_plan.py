"""The ChatGPT plan's own limits (5-hour and weekly use), read from Codex for the plan meter.

`codex exec --json` doesn't report them, but Codex's app server answers `account/rateLimits/read` with no model call and
no extra sign-in. It is asked at start-up, every 10 minutes while Workforce runs, and right after a GPT step or a hit
limit (at most every few minutes), and never on the event loop. The reading lands on the shared ledger (one ChatGPT
account covers every business), like the Claude plan's."""
from __future__ import annotations

import asyncio
import json
import math
import subprocess
import threading
import time
from typing import TYPE_CHECKING

from . import errorlog
from .providers import codex_login
from .providers.claude_login import kill_tree

if TYPE_CHECKING:
    from .org import Org

EVERY_S = 300.0        # after a GPT step: at most one reading this often
AT_LIMIT_S = 30.0      # after a step that hit the plan's limit: one now, but not one for each of the staff it stopped
PERIOD_S = 600.0       # with no GPT step at all: still one this often (the owner's other Codex apps use the plan too)
TICK_S = 60.0          # how often the timer looks whether that one is due
TIMEOUT_S = 15.0       # less than start_turn holds the other Codex runs back for
GRACE_S = 3.0          # after its answer, Codex gets this long to stop by itself
STALE_S = 3600.0       # readings have failed for this long: the last percentages are history, not the plan's use now
STOP_S = 2.0           # closing Workforce waits no longer than this for a reading's Codex to end
NAMES = {300: "five_hour", 10080: "seven_day"}      # window length in minutes -> the Claude plan's name for it
ASK = ({"id": 0, "method": "initialize",
        "params": {"clientInfo": {"name": "workforce", "title": "Workforce", "version": "0.1"}}},
       {"method": "initialized"}, {"id": 1, "method": "account/rateLimits/read"})
_last = 0.0            # when the last reading was started
_tasks: set = set()    # readings under way (asyncio keeps no hold on a task by itself)
_procs: set = set()    # their Codex programs, until each has stopped: ended when Workforce closes
_ticker = None         # the task that takes the 10-minute readings
clock = time.time


def window_name(minutes) -> str:
    """five_hour or seven_day for those window lengths, else the length itself ("60m"), which the meter doesn't show."""
    try:
        m = int(minutes)
    except (TypeError, ValueError, OverflowError):
        return "other"
    return NAMES.get(m) or f"{m}m"


def _num(x) -> float | None:
    """x when it is a real, finite number: not text, not true/false, not NaN or infinity."""
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return None
    try:
        return float(x) if math.isfinite(x) else None
    except OverflowError:
        return None


def _when(x) -> float | None:
    """x as a time in seconds, or None. One given in milliseconds is put right: a window that 'resets' thousands of
    years from now would show its old percentage for ever."""
    t = _num(x)
    if t is not None and t >= 1e11:     # seconds don't get there before the year 5138
        t /= 1000
    return t if t is not None and 0 < t < 1e11 else None


def clean(plan) -> dict:
    """A reading with only what can be trusted left in it: {"seen_at", "windows": {name: {"pct", "resets_at",
    "minutes"}}}, or {} when no window is. This is the one place a reading is checked, whether Codex just gave it or
    state.json did: a damaged file must not stop the dashboard loading, and a bad number must never reach the meter.
    A percentage that isn't a number from 0 to 100 drops its window; a time that isn't one is left out."""
    wins = plan.get("windows") if isinstance(plan, dict) else None
    out: dict = {}
    for name, w in (wins.items() if isinstance(wins, dict) else ()):
        pct = _num(w.get("pct")) if isinstance(w, dict) else None
        if isinstance(name, str) and pct is not None and 0 <= pct <= 100:
            mins = w.get("minutes")
            out[name] = {"pct": round(pct, 1), "resets_at": _when(w.get("resets_at")),
                         "minutes": mins if isinstance(mins, int) and not isinstance(mins, bool) else None}
    return {"seen_at": _when(plan.get("seen_at")), "windows": out} if out else {}


def parse(result: dict | None, now: float | None = None) -> dict:
    """The `account/rateLimits/read` answer as {"seen_at", "windows": {name: {"pct", "resets_at", "minutes"}}}, or {} when
    it holds no usable window. The `codex` bucket is the plan's own; the older single-bucket field stands in for it.
    Nothing else of the answer is kept: it also names the account."""
    result = result if isinstance(result, dict) else {}
    by_id = result.get("rateLimitsByLimitId")
    snap = (by_id.get("codex") if isinstance(by_id, dict) else None) or result.get("rateLimits")
    out: dict = {}
    for key in ("primary", "secondary"):
        w = snap.get(key) if isinstance(snap, dict) else None
        if isinstance(w, dict):
            out[window_name(w.get("windowDurationMins"))] = {"pct": w.get("usedPercent"), "resets_at": w.get("resetsAt"),
                                                             "minutes": w.get("windowDurationMins")}
    return clean({"seen_at": now or clock(), "windows": out})


def fetch(cfg: dict, timeout: float = TIMEOUT_S) -> dict | None:
    """Ask Codex (a short-lived app server) for the plan's limits. None when it can't say. It waits for the answer, so
    it's not for the event loop, but not for Codex to stop afterwards: _end sees to that in the background."""
    path = codex_login.codex_path(cfg)
    if not path:
        return None
    kw = ({"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)} if codex_login.IS_WINDOWS
          else {"start_new_session": True})        # no window flashing up; its own group, so kill_tree can end it
    try:
        p = subprocess.Popen([path, "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace",
                             env=codex_login.subscription_env(cfg), **kw)
    except (OSError, ValueError):
        return None
    _procs.add(p)
    timer = threading.Timer(timeout, kill_tree, [p])     # it never answered: the read below ends when it's gone
    timer.daemon = True                                  # ...and a closing Workforce doesn't wait for this either
    timer.start()
    try:
        p.stdin.write("".join(json.dumps(m) + "\n" for m in ASK))
        p.stdin.flush()                 # and stays open: Codex stops, without answering, when its input ends
        for line in p.stdout:           # other news comes first (skills/changed, account/updated): skipped
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if not isinstance(ev, dict) or "method" in ev:
                continue
            if ev.get("id") == 1:
                return ev["result"] if isinstance(ev.get("result"), dict) else None
    except (OSError, ValueError):       # it went away while being asked
        pass
    finally:
        timer.cancel()
        threading.Thread(target=_end, args=(p,), daemon=True).start()
    return None


def _end(p) -> None:
    """Close a Codex that has been asked: it stops by itself when its input ends, which is kinder to its sign-in file
    than a kill, and is ended if it hasn't after a few seconds. Nobody waits for this."""
    try:
        try:
            p.stdin.close()
            p.wait(GRACE_S)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass
        if p.poll() is None:
            kill_tree(p)
        try:
            p.wait(5)
            p.stdout.close()
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass
    finally:
        _procs.discard(p)


def _off_loop(fn, *args) -> asyncio.Future:
    """Run a call that waits in a thread of its own and give its result to the event loop (None if it raised). Not
    asyncio.to_thread: a closing Workforce waits for those threads, and a reading is never worth waiting for."""
    loop = asyncio.get_running_loop()
    fut = loop.create_future()

    def work() -> None:
        try:
            got = fn(*args)
        except Exception as e:  # noqa: BLE001
            errorlog.note("reading the ChatGPT plan", e)
            got = None
        try:
            loop.call_soon_threadsafe(lambda: fut.done() or fut.set_result(got))
        except RuntimeError:            # Workforce closed meanwhile
            pass
    threading.Thread(target=work, daemon=True).start()
    return fut


async def read(org: "Org") -> bool:
    """Take a reading now, if Codex is installed and signed in with ChatGPT, and put it on the ledger. True when it
    got one."""
    status = await _off_loop(codex_login.login_status, org.cfg)     # may start a program: off the event loop
    if not (status or {}).get("loggedIn"):
        org.note_gpt_plan({})           # nothing new, but the dashboards hear that the meter has nothing to show
        return False
    # One Codex starts at a time, as they share a sign-in file. This one may renew the sign-in while it looks up the
    # limits, so the others wait for its answer (under a second, as a rule), not just for it to be up.
    async with codex_login.start_turn():
        snap = parse(await _off_loop(fetch, org.cfg, TIMEOUT_S))
    org.note_gpt_plan(snap)
    return bool(snap)


def start(org: "Org") -> None:      # tests replace this, so they never start a Codex
    """Begin a reading in the background, on the event loop that is running."""
    async def go() -> None:
        try:
            await read(org)
        except Exception as e:  # noqa: BLE001 - a meter without a reading says so; it's never worth an error
            errorlog.note("reading the ChatGPT plan", e)
    task = asyncio.get_running_loop().create_task(go())
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


def after_step(org: "Org", limit: bool = False, gap: float | None = None) -> None:
    """A GPT step ended (or Workforce just started): take a reading in the background unless one was taken in the last few
    minutes. `limit`: the step hit the plan's limit, so the meter is wrong now and doesn't wait for the timer. `gap`:
    another wait than those, in seconds (keep_reading's). Never waits and never raises: the step that called it goes on
    either way."""
    global _last
    try:
        if not codex_login._usable(org.cfg):     # demo mode, or GPT is switched off
            return
        now = clock()
        if now - _last < (gap if gap is not None else AT_LIMIT_S if limit else EVERY_S):
            return
        start(org)
        _last = now
    except Exception as e:  # noqa: BLE001
        errorlog.note("reading the ChatGPT plan", e)


def keep_reading(get_org) -> None:
    """While Workforce runs, take a reading every 10 minutes even when no GPT step ends: the owner's other Codex apps
    use the same plan, and a step that ended inside after_step's few minutes was never counted. It goes through
    after_step (same conditions, same clock), so the two never both ask. stop() ends it."""
    global _ticker
    loop = asyncio.get_running_loop()
    if _ticker and not _ticker.done() and _ticker.get_loop() is loop:
        return

    async def tick() -> None:
        while True:
            await asyncio.sleep(TICK_S)
            try:
                after_step(get_org(), gap=PERIOD_S)
            except Exception as e:  # noqa: BLE001 - no business is open just now
                errorlog.note("reading the ChatGPT plan", e)
    _ticker = loop.create_task(tick())


def stop() -> None:
    """Workforce is closing: no more readings, and one under way is dropped and its Codex ended, not waited for."""
    global _ticker
    for task in [_ticker, *_tasks]:
        try:
            if task:
                task.cancel()
        except RuntimeError:            # its event loop is gone already
            pass
    _ticker = None
    procs = list(_procs)
    if procs:
        ender = threading.Thread(target=lambda: [kill_tree(p) for p in procs], daemon=True)
        ender.start()
        ender.join(STOP_S)
