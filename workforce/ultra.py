"""Ultra mode: a switch per business (Org.ultra). The boss accepts a much higher bill in tokens for faster, better work:
more side-by-side work, deeper runs, second checks. Nothing here changes cfg: everything asks active() at the moment of
use, so switching off puts it all back. It rests while the Claude plan is nearly used up or a budget has stopped the
business, and does nothing in local mode. Approvals, plans, budgets and who runs on which model stay as they are."""
from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .org import Org

LOCAL_WHY = "Local mode is on, so Ultra does nothing."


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
        if most > 0 and used is not None and resets and now < float(resets) and used >= most:
            over.append((float(resets), label, used))
    if not over:
        return ""
    resets, label, used = max(over)      # the one that lasts longest
    return (f"the Claude plan's {label} use is at {used:.0f}% (Ultra rests at {most:.0f}%), until "
            f"{time.strftime('%b %d, %H:%M', time.localtime(resets))}.")


def active(org: "Org") -> bool:
    return org.ultra and org.brain_mode != "local" and not why_resting(org)


def status(org: "Org") -> dict:
    """What the dashboard shows."""
    local = org.brain_mode == "local"
    why = "" if not org.ultra else LOCAL_WHY if local else why_resting(org)
    return {"on": org.ultra, "resting": bool(why) and not local, "why": why}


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
    return {**tier, "effort": {"": "high", "minimal": "low", "low": "medium", "medium": "high"}.get(now, now)}


@asynccontextmanager
async def slot(main: asyncio.Semaphore, size: int, rt):
    """Where a Claude call waits its turn. When `main` is full, a call from a business in Ultra can use a second one of
    the same size: twice as many at once. Switched off while it waited, it goes back to the normal line."""
    org = getattr(rt, "org", None)
    if main.locked() and org is not None and active(org):
        if not hasattr(main, "ultra_extra"):
            main.ultra_extra = asyncio.Semaphore(max(1, size))
        async with main.ultra_extra:
            if active(org):
                yield
                return
    async with main:
        yield
