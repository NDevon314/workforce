"""GPT covers for Claude when the Claude plan hits its limit (the `codex.backup` switch).

The limit is noted on the shared ledger, because every business on this computer uses the one plan. Until it resets,
each step on a Claude tier runs on the GPT tier that stands in for it (`gpt_backup_for`). Nobody's own tier changes, and
the choice is made again at every step, so work is back on Claude as soon as it resets. When GPT can't take it, the
Claude error stands and the work is parked as it is without a backup."""
from __future__ import annotations

import os
import time
from typing import TYPE_CHECKING

from . import infra
from .config import GPT, PAID, real_provider
from .providers import ProviderError, codex_login

if TYPE_CHECKING:
    from .models import Agent
    from .org import Org

UNKNOWN_S = 1800      # the limit's reset time isn't known: try Claude again after this long
clock = time.time


# ---------------------------------------------------------------------------------------------- the limit
def limited_until(org: "Org", now: float | None = None) -> float:
    """When work goes back to Claude, or 0 when the Claude plan isn't at its limit."""
    until = float(org.ledger.claude_limit.get("until") or 0)
    return until if until > (now or clock()) else 0.0


def on_plan(org: "Org", tier: str) -> bool:
    """A Claude tier that runs on the Claude plan sign-in, not on an API key."""
    kind = real_provider(org.cfg["tiers"].get(tier, {}))
    if kind == "claude_code":
        return bool(org.cfg["claude_code"].get("use_subscription", True)) or not os.environ.get(
            org.cfg.get("anthropic", {}).get("api_key_env", "ANTHROPIC_API_KEY"))
    return kind in PAID and org.claude_via == "login"


def note_limit(org: "Org", text: str, resets: float = 0.0) -> None:
    """The Claude plan's limit was hit: remember until when, and let GPT take over in every business."""
    now, led = clock(), org.ledger
    if not resets:
        resets = max([float(w["resets_at"]) for w in led.plan_view(now)["windows"].values()
                      if w.get("resets_at") and w.get("status") == "rejected"] or [0.0])
    resets = resets or infra.reset_time(text, now)
    old = led.claude_limit if limited_until(org, now) else {}
    if not old or (resets and resets > float(old.get("resets") or 0)):
        until = max(resets, now) + 60 if resets else now + UNKNOWN_S
        led.claude_limit = {"until": until, "resets": resets, "text": text, "picks": old.get("picks") or {}}
    for o in led.orgs:
        tick(o)


def step_failed(org: "Org", tier: str, e: ProviderError) -> bool:
    """A step on `tier` failed. Note a plan limit; True when it was the Claude plan's."""
    limit, resets = getattr(e, "limit", ""), float(getattr(e, "resets_at", 0) or 0)
    if real_provider(org.cfg["tiers"].get(tier, {})) in GPT:
        if (limit == "gpt" or isinstance(e, codex_login.GPTLimit)) and not codex_login.limited_until():
            codex_login.note_limit(resets)
        return False
    if limit != "claude" or not on_plan(org, tier):
        return False
    note_limit(org, str(e), resets)
    return True


def run_failed(org: "Org", tier: str, result: str) -> None:
    """A whole-agent run (Claude Code) ended blocked: its result is the plan's limit message when that's why."""
    if on_plan(org, tier) and infra.plan_limit(result):
        note_limit(org, result)


def claude_error(org: "Org") -> ProviderError | None:
    """The limit error Claude gave, for a step GPT couldn't do either."""
    lim = org.ledger.claude_limit
    if not lim.get("text"):
        return None
    e = ProviderError(lim["text"])
    e.limit, e.resets_at = "claude", float(lim.get("resets") or 0)
    return e


# ---------------------------------------------------------------------------------------------- GPT instead
def cover(org: "Org", tier: str, now: float | None = None) -> str | None:
    """The GPT tier standing in for this Claude tier right now, or None: no limit, switched off, or GPT can't run."""
    if (not limited_until(org, now) or org.brain_mode == "local" or not on_plan(org, tier)
            or not org.cfg.get("codex", {}).get("backup")):
        return None
    gpt = next((n for n, tc in org.cfg["tiers"].items()
                if real_provider(tc) in GPT and tier in (tc.get("gpt_backup_for") or [])), None)
    return gpt if gpt and codex_login.gpt_ready(org.cfg) else None


def picks_up(org: "Org", a: "Agent | None", tier: str, key: str, why: str, stopped_ts: float, now: float) -> bool:
    """Can GPT take over work the Claude limit stopped? Straight away the first time. If that fails too, again after 2
    minutes, 8, 32 and so on, so a GPT that doesn't work can't send the same work round and round."""
    if not a or not a.alive or not infra.plan_limit(why) or not cover(org, org.effective_for(tier), now):
        return False
    picks = org.ledger.claude_limit["picks"]
    n = picks.get(key, 0)
    if n and now - stopped_ts < 120 * 4 ** (n - 1):
        return False
    picks[key] = n + 1
    return True


# ---------------------------------------------------------------------------------------------- telling people
def _when(ts: float, now: float) -> str:
    t, clock_s = time.localtime(ts), time.strftime("%I:%M %p", time.localtime(ts)).lstrip("0")
    if t[:3] == time.localtime(now)[:3]:
        return clock_s
    return f"{time.strftime('%A' if ts - now < 6 * 86400 else '%B %d', t)}, {clock_s}"


def tick(org: "Org") -> None:
    """Keep the cards right, and say once in the feed that GPT took over."""
    now = clock()
    for rt in list(org.runtimes.values()):
        rt.effective_tier()
    if not limited_until(org, now) or not any(
            a.alive and cover(org, org.effective_for(a.tier), now) for a in org.agents.values()):
        return
    resets, said = float(org.ledger.claude_limit.get("resets") or 0), org.gpt_cover_said
    if said and not (said["resets"] and resets > said["resets"] + 3600):   # a later limit (the weekly one) is news
        return
    org.gpt_cover_said = {"resets": resets}
    org._dirty = True
    org._feed("system", f"Claude's plan limit is reached until {_when(resets, now)}, so GPT is covering for it." if resets
              else "Claude's plan limit is reached, so GPT is covering for it until the limit resets.", from_id="system")


def claude_worked(org: "Org", tier: str) -> None:
    """A model call on this tier went through. After a limit, that's the proof that Claude is back: say so once."""
    led = org.ledger
    if not (led.claude_limit or any(o.gpt_cover_said for o in led.orgs)) or not on_plan(org, tier) or limited_until(org):
        return
    led.claude_limit = {}
    for o in led.orgs:
        o._dirty = True
        if o.gpt_cover_said:
            o.gpt_cover_said = {}
            o._feed("system", "Claude is back, so GPT has stopped covering for it.", from_id="system")
