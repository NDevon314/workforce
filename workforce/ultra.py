"""Ultra mode: a switch per business (Org.ultra). The boss accepts a much higher bill in tokens for faster, better work:
stronger models, more side-by-side work, deeper runs, second checks. Nothing here changes cfg: everything asks active() at the moment of
use, so switching off puts it all back. On automatic (Org.ultra_auto) it also rests while the plan is used ahead of a line
that reaches nearly all of it at the reset, and comes back when there's room. It rests while the Claude plan is nearly used up or a budget has stopped the
business, and does nothing in local mode. Approvals, plans, budgets and models the boss picked for someone stay as they
are."""
from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .org import Org

LOCAL_WHY = "Local mode is on, so Ultra does nothing."


SPANS = {"five_hour": (5 * 3600, "5-hour"), "seven_day": (7 * 86400, "weekly")}
TOO_FAST = 95                    # percent of the plan used at the reset, at this pace: it would run out (forecast, for the manager)
# Ultra on automatic may use the plan up to a line that climbs to 95% at the reset. What's above the line is for normal work
# and the boss's own chats. Where the line starts: 20% of a session, so 15% is kept for each hour to come, and 12% of a week,
# about what one full session takes.
START = {"five_hour": 20, "seven_day": 12}
BACK = {"five_hour": 5, "seven_day": 2}      # having rested, back this far below the line: at least 20 minutes, or 4 hours
LOOK_BACK_S = 900                # the pace of the last 15 minutes or more, once there's that much to go by


def note_pace(ledger, now: float) -> None:
    """Keep the 5-hour readings of the last hour (Org.note_plan)."""
    w = (ledger.plan.get("windows") or {}).get("five_hour") or {}
    if w.get("pct") is not None and w.get("resets_at"):
        ledger.pace = [x for x in ledger.pace if now - x[0] < 3600] + [(now, w["pct"], float(w["resets_at"]))]


def forecast(ledger, name: str, now: float) -> float | None:
    """Percent of the Claude plan used when this window resets, if work goes on at this pace. None: not known."""
    w = (ledger.plan.get("windows") or {}).get(name) or {}
    used, resets = w.get("pct"), float(w.get("resets_at") or 0)
    if used is None or now >= resets:
        return None
    left = resets - now
    if name == "five_hour":
        old = [x for x in ledger.pace if x[2] == resets and now - x[0] >= LOOK_BACK_S]
        if old:
            t, before, _ = old[-1]
            return used + max(0.0, used - before) / (now - t) * left
    since = max(now - (resets - SPANS[name][0]), 1.0)
    if since < 600 or since < 1800 and used < (10 if name == "five_hour" else 25):   # a window that just began says little yet
        return None
    return used + used / since * left


def line(name: str, resets: float, now: float, most: float = 90) -> float:
    """Percent of this window Ultra on automatic may have used by now. It ends 5 above the usual rest (most), at 95 by
    default. A lower `most` lowers all of it."""
    left = min(1.0, max(0.0, (resets - now) / SPANS[name][0]))
    most = most or 90
    top = max(most, min(most + 5, TOO_FAST))
    return top * (1 - (1 - START[name] / TOO_FAST) * left)


def too_fast(ledger, now: float, most: float = 90) -> str:
    """For Ultra on automatic: why it holds back so the Claude plan lasts until its reset, or "" while there's room."""
    over = []
    for name in SPANS:
        w = (ledger.plan.get("windows") or {}).get(name) or {}
        used, resets = w.get("pct"), float(w.get("resets_at") or 0)
        if used is None or now >= resets:
            ledger.pace_rest.discard(name)
            continue
        if used >= line(name, resets, now, most) - (BACK[name] if name in ledger.pace_rest else 0):
            ledger.pace_rest.add(name)
            over.append((resets, name))
        else:
            ledger.pace_rest.discard(name)
    if not over:
        return ""
    resets, name = max(over)             # the one that lasts longest
    return (f"so the Claude plan's {SPANS[name][1]} use lasts until {time.strftime('%b %d, %H:%M', time.localtime(resets))}. "
            "It comes back by itself when there's room.")


def why_resting(org: "Org", now: float | None = None) -> str:
    """Why Ultra should hold back for now, or "". Plan windows that have reset since they were read don't count."""
    if org._over_budget(None):
        return "the company budget is used up."
    most = float(org.cfg["limits"].get("ultra_rest_pct", 90) or 0)
    now = now or time.time()
    over = []
    for name, label in (("five_hour", "5-hour"), ("seven_day", "weekly")):
        w = (org.ledger.plan.get("windows") or {}).get(name) or {}
        used, resets = w.get("pct"), w.get("resets_at")
        if org.ultra_auto and name == "five_hour":       # its line goes a little further, close to the reset (too_fast)
            continue
        if most > 0 and used is not None and resets and now < float(resets) and used >= most:
            over.append((float(resets), label, used))
    if not over:
        return too_fast(org.ledger, now, most) if org.ultra_auto else ""
    resets, label, used = max(over)      # the one that lasts longest
    return (f"the Claude plan's {label} use is at {used:.0f}% (Ultra rests at {most:.0f}%), until "
            f"{time.strftime('%b %d, %H:%M', time.localtime(resets))}.")


def active(org: "Org") -> bool:
    return org.ultra and org.brain_mode != "local" and not why_resting(org)


def status(org: "Org") -> dict:
    """What the dashboard shows."""
    local = org.brain_mode == "local"
    why = "" if not org.ultra else LOCAL_WHY if local else why_resting(org)
    return {"on": org.ultra, "auto": org.ultra and org.ultra_auto, "resting": bool(why) and not local, "why": why}


STRONGER = {"haiku": "sonnet", "sonnet": "opus"}        # Opus stays: Fable has a small limit of its own and costs twice as much
EFFORT = {"": "high", "minimal": "low", "low": "medium", "medium": "high"}


def upgrade(org: "Org", a, tc: dict) -> dict:
    """The tier settings someone runs with in Ultra: one step stronger, unless the boss picked their model or that
    stronger model's own limit is reached."""
    if not active(org) or (a is not None and a.model_choice):
        return tc
    from . import gpt_backup, model_picker
    from .config import PAID, real_provider
    kind, model = real_provider(tc), str(tc.get("model") or "")
    if kind in PAID:
        now = next((line for line in STRONGER if line in model.lower()), "")
        up = STRONGER.get(now)
        if not up or up in gpt_backup.limits(org):
            return tc
        full = next((key for key in model_picker.CLAUDE if key.split("-")[1] == up), up)
        return {**tc, "model": full if model_picker.CLAUDE_ID.fullmatch(model) else up}      # Claude Code takes "opus" too
    if kind == "codex":
        lead = str(org.cfg["tiers"].get("gpt_lead", {}).get("model") or "")
        effort = str(tc.get("effort") or "")
        return {**tc, "model": lead if lead and "luna" in model.lower() else model, "effort": EFFORT.get(effort, effort)}
    return tc


def settings(org: "Org", a, tier: str) -> dict:
    """What someone runs with on this tier right now: the boss's pick for them, else the tier's, stronger in Ultra."""
    from . import model_picker
    return upgrade(org, a, model_picker.settings(org.cfg, a, tier))


def more(org: "Org", n: int) -> int:
    """A step or turn limit: half as much again, so a deeper run doesn't fail at it."""
    return n * 3 // 2 if active(org) else n


def max_reports(org: "Org") -> int:
    h = org.cfg["hiring"]
    n = int(h["max_reports"])
    return max(n, int(h.get("ultra_max_reports", 12))) if active(org) else n


def claude_effort(cc: dict, tier: dict) -> list[str]:
    """The effort flag for an Ultra Claude Code run. One you put in claude_code.extra_args wins, then the tier's."""
    if any(str(x).split("=")[0] == "--effort" for x in cc.get("extra_args") or []):
        return []
    return ["--effort", str(tier.get("effort") or "high")]


def codex_tier(org: "Org", tier: dict) -> dict:
    """The tier for one GPT engineer run: in Ultra, one step more effort, up to high."""
    if not active(org):
        return tier
    now = str(tier.get("effort") or "")
    return {**tier, "effort": EFFORT.get(now, now)}


async def _in_line(rt) -> None:
    """Say on the card that someone waits in line, and that they're not stuck."""
    while True:
        rt.agent.activity = "Waiting for a turn on Claude"
        rt.touch()
        await asyncio.sleep(15)


@asynccontextmanager
async def _turn(sem: asyncio.Semaphore, rt):
    note = asyncio.create_task(_in_line(rt)) if sem.locked() and rt is not None else None
    try:
        await sem.acquire()
    finally:
        if note:
            note.cancel()
    if note:
        rt.agent.activity = "Thinking (Claude)"
        rt.touch()
    try:
        yield
    finally:
        sem.release()


@asynccontextmanager
async def slot(main: asyncio.Semaphore, size: int, rt):
    """Where a Claude call waits its turn. When `main` is full, a call from a business in Ultra can use a second one of
    the same size: twice as many at once. Switched off while it waited, it goes back to the normal line."""
    org = getattr(rt, "org", None)
    if main.locked() and org is not None and active(org):
        if not hasattr(main, "ultra_extra"):
            main.ultra_extra = asyncio.Semaphore(max(1, size))
        async with _turn(main.ultra_extra, rt):
            if active(org):
                yield
                return
    async with _turn(main, rt):
        yield
