"""GPT's pace: the ChatGPT plan's week is used along a line that reaches 95% at its reset (the `codex.pace` setting).

Above the line GPT is eased off. New tasks and turns of GPT staff run on the Claude role beside theirs, leaders no longer say
why_claude (plan_share), and while Claude is at its limit GPT only does what an open request of the boss hangs on. The
rest stays in line for Claude's reset, which is no failure. What runs on GPT finishes there, and a GPT model the boss
picked for someone stays.

Work that waits belongs to neither plan and holds nothing. Who does it is chosen when it really starts (choose, mark), from
how things are then: after a pause, a restart or a wait for memory too.

The plan sometimes resets early. A clearly lower percentage or a moved reset time counts once a second reading agrees;
then the line starts again. It all goes by `ledger.gpt_week`, the last reading that was believed, saved with every business.
Only with a Claude plan connected: a business that has just GPT is never slowed down."""
from __future__ import annotations

import time
from typing import TYPE_CHECKING

from . import gpt_backup, gpt_plan, infra, model_picker
from .config import GPT, PAID, real_provider, tier_available
from .models import BLOCKED, ERROR, PAUSED
from .providers import codex_login

if TYPE_CHECKING:
    from .models import Agent, Task
    from .org import ClaudeLedger, Org

WEEK_S = 7 * 86400
START, TOP = 5.0, 95.0     # percent of the week GPT may have used when it begins, and at its reset. The last 5% is a reserve
BACK = 2.0                 # once eased off: back this far below the line, about four hours without GPT
FELL = 3.0                 # percentage points: a reading this much lower isn't rounding
MOVED_S = 3600.0           # the reset time wobbles by a second between readings, not by this
MOST, LEAST = 8, 2         # tasks GPT may have at once with Claude at its limit: just above the line, and far above it
SAME_S = 1.0               # turns() is looked up this often, and after every start and end
LOOK_S = 2.0               # who waits in the middle of a task, or to start a program, looks this often
NEAR_END = 80              # percent done, by the worker's own count: nearly finished
WAITING = "Waiting for Claude's reset: GPT use is eased off"


# ---------------------------------------------------------------------------------------------- the line and the week
def line(resets: float, now: float) -> float:
    """Percent of the week GPT may have used by now."""
    return TOP - (TOP - START) * min(1.0, max(0.0, (resets - now) / WEEK_S))


def clean(week) -> dict:
    """A saved gpt_week with only what can be trusted in it, or {}."""
    def reading(w) -> dict:
        got = gpt_plan.clean({"seen_at": w.get("seen_at"), "windows": {"seven_day": w}}) if isinstance(w, dict) else {}
        win = (got.get("windows") or {}).get("seven_day") or {}
        return ({"pct": win["pct"], "resets_at": win["resets_at"], "seen_at": got["seen_at"]}
                if win.get("resets_at") and got.get("seen_at") else {})
    out = reading(week)
    return {**out, "eased": week.get("eased") is True, "odd": reading(week.get("odd"))} if out else {}


def _differs(old: dict, new: dict) -> bool:
    return old["pct"] - new["pct"] >= FELL or abs(new["resets_at"] - old["resets_at"]) > MOVED_S


def note(led: "ClaudeLedger", now: float | None = None) -> str:
    """Take the newest reading (ledger.gpt_plan). Returns what to tell the boss when the week was reset early, or ""."""
    now = now or time.time()
    win = (led.gpt_plan.get("windows") or {}).get("seven_day") or {}
    new = {"pct": win.get("pct"), "resets_at": win.get("resets_at"), "seen_at": led.gpt_plan.get("seen_at") or 0}
    old, said = led.gpt_week, ""
    if new["pct"] is None or not new["resets_at"] or new["resets_at"] <= now or old and new["seen_at"] <= old["seen_at"]:
        return ""                                      # nothing in it, or older than what we have
    eased = bool(old and old["eased"])
    if old and now < old["resets_at"] and _differs(old, new):
        odd = old["odd"]
        if not odd or new["seen_at"] <= odd["seen_at"] or _differs(odd, new):      # once is no proof: wait for the next one
            if not odd or new["seen_at"] > odd["seen_at"]:
                led.gpt_week = {**old, "odd": new}
            return ""
        eased = False
        # A week nobody has used yet moves its reset time along with the clock: no news. look() decides below if it's over.
        if old["pct"] - new["pct"] >= FELL or old["pct"] >= 1 and new["pct"] <= old["pct"]:
            said = ("ChatGPT's weekly limit was reset early: "
                    f"{new['pct']:.0f}% is used now, it was {old['pct']:.0f}%." if new["pct"] < old["pct"] else
                    "ChatGPT's week has a new end: " + time.strftime("%b %d, %H:%M", time.localtime(new["resets_at"])) + ".")
    elif old and now >= old["resets_at"]:
        eased = False
    led.gpt_week = {**new, "eased": eased, "odd": {}}
    look(led, now)
    return said + (" GPT is used normally again." if said and old["eased"] and not led.gpt_week["eased"] else "")


def look(led: "ClaudeLedger", now: float | None = None) -> bool:
    """Ease off or come back, as the line says now. True when that changed."""
    now, week = now or time.time(), led.gpt_week
    if not week:
        return False
    eased = now < week["resets_at"] and week["pct"] >= line(week["resets_at"], now) - (BACK if week["eased"] else 0)
    if eased == week["eased"]:
        return False
    led.gpt_week = {**week, "eased": eased}
    return True


# ---------------------------------------------------------------------------------------------- who it slows down
def on(org: "Org") -> bool:
    """Only where Claude's plan can do the work instead: not in Local mode, with GPT as the main provider, or with no
    Claude plan connected (an API key costs money for each step)."""
    return (bool(org.cfg.get("codex", {}).get("pace", True)) and org.brain_mode != "local" and org.claude_via == "login"
            and not gpt_backup.primary(org) and not gpt_backup.missing(org))


def eased(org: "Org") -> bool:
    week = org.ledger.gpt_week
    return bool(week and week["eased"] and time.time() < week["resets_at"]) and on(org)


def view(org: "Org") -> dict | None:
    """For the plan meter: the line now, and whether GPT is eased off. None when there's no line to keep."""
    week, now = org.ledger.gpt_week, time.time()
    return ({"line": round(line(week["resets_at"], now), 1), "eased": eased(org)}
            if week and now < week["resets_at"] and on(org) and org.gpt_plan_on() else None)


def _kind(org: "Org", tier: str | None) -> str:
    return real_provider(org.cfg["tiers"].get(tier or "", {}))


def _claude_beside(org: "Org", a: "Agent", tier: str) -> str | None:
    """The Claude role that does what this GPT one does, limit or not."""
    able = [t for t in org.cfg["tiers"].get(tier, {}).get("gpt_backup_for") or []
            if t in org.cfg["tiers"] and gpt_backup.on_plan(org, t) and tier_available(org.cfg, t)]
    usual = org.cfg["hiring"]["leader_tiers" if a.kind == "leader" else "worker_tiers"]
    return next((t for t in able if t in usual), able[0] if able else None)


def _own(org: "Org", a: "Agent", t: "Task | None") -> str:
    return org.effective_for(t.run_tier if t and t.run_tier in org.cfg["tiers"] else model_picker.route(org.cfg, a))


def _no_claude(org: "Org", a: "Agent", t: "Task") -> bool:
    """Would this task run on GPT, or not at all, now? Its worker is on GPT or Claude, and Claude is at its limit."""
    tier = _own(org, a, t)
    claude = _claude_beside(org, a, tier) if _kind(org, tier) in GPT else tier if gpt_backup.on_plan(org, tier) else None
    return bool(claude and gpt_backup.limited_until(org, tier=claude))


def _nearly(a: "Agent", t: "Task") -> bool:
    """Nearly finished: by the worker's own count, or its checks asked for a fix."""
    return bool(t.bounces or t.guard_bounced or a.current_task_id == t.id and (a.progress or 0) >= NEAR_END)


def _request(org: "Org", a: "Agent | None", t: "Task") -> str:
    """The open request of the boss this task is for (its own id when it stands alone), or ""."""
    d = org.directives.get(t.directive_id or "")
    if d and d.status == "open":
        return d.id
    return t.id if a and _nearly(a, t) or d is None and org._from_boss(t) else ""


def _can_run(org: "Org", a: "Agent | None", t: "Task", now: float) -> bool:
    """Could this task go on right now, if a model were free for it?"""
    from . import plans, roadmaps
    rt = org.runtimes.get(a.id) if a else None
    return bool(a and a.alive and a.status not in (PAUSED, BLOCKED) and not (rt and rt.paused)
                and (a.status != ERROR or infra.service_of(a.stuck_reason) == "claude")      # its limit is what GPT covers for
                and a.current_task_id in (None, "", t.id) and not t.waiting_for
                and (t.status in ("queued", "in_progress") or t.status == "blocked" and t.infra_service == "claude"
                     and not gpt_backup.too_soon(org, t.id, t.blocked_ts, now))
                and not roadmaps.holds_start(org, t)
                and (t.research_only or t.first_started_ts or not plans.waiting(org, org.directives.get(t.directive_id or ""))))


def _gpt_can(org: "Org", a: "Agent", t: "Task") -> bool:
    """Could GPT do it? Not what its sandbox stopped before, or Claude's work with the backup off."""
    if not codex_login.gpt_ready(org.cfg):
        return False
    return _kind(org, _own(org, a, t)) in GPT or bool(
        not t.needs_claude and org.cfg["codex"].get("backup") and gpt_backup._stand_in(org, _own(org, a, t)))


def _on_local(org: "Org", a: "Agent", t: "Task") -> bool:
    rt = org.runtimes.get(a.id)
    tier = rt._pinned_tier if rt and a.current_task_id == t.id else None
    return bool(tier) and _kind(org, tier) not in GPT | PAID


def places(week: dict, now: float) -> int:
    """How many tasks GPT may have at once, in all businesses together, while it's eased off and Claude is at its limit: fewer
    the further it is above the line."""
    if week["pct"] >= TOP:       # the reserve is for what the boss writes and the models they picked
        return 0
    return max(LEAST, MOST - int(max(0.0, week["pct"] - line(week["resets_at"], now))))


def turns(led: "ClaudeLedger", now: float | None = None) -> set:
    """The tasks GPT may start now: {(business, task id)}. One for each open request of the boss where nothing else can
    move, those that stood still longest first, and nearly finished work before all of them.

    Only a task that GPT works on right now takes a place (t.on_gpt, see mark). What waits has nothing: it's asked again
    each time, and gets its turn by how long it waited. An engineer who found no memory at its last look doesn't keep
    others waiting, but may start while a place is free."""
    now = now or time.time()
    if led.gpt_turns and 0 <= now - led.gpt_turns[0] < SAME_S:
        return led.gpt_turns[1]
    free, moving, since, waiting = places(led.gpt_week, now), set(), {}, []
    for org in led.orgs:
        if org.halted or not on(org):
            continue
        for t in org.tasks.values():
            a, rt = org.agents.get(t.assignee_id or ""), org.runtimes.get(t.assignee_id or "")
            key = (id(org), _request(org, a, t))
            if t.on_gpt:
                moving.add(key)
                free -= 1
            elif not t.open:
                since[key] = max(since.get(key, 0), t.updated_ts)
            elif key[1] and _can_run(org, a, t, now):
                if t.assigned_by == "human" or not _no_claude(org, a, t) or _on_local(org, a, t):
                    moving.add(key)
                elif _gpt_can(org, a, t) and (t.status != "in_progress" or not rt or rt.gpt_asks):
                    waiting.append((bool(rt and rt.gpt_short and a.current_task_id == t.id), org, a, t, key))

    def first(w) -> tuple:
        short, _, a, t, key = w
        return short, not _nearly(a, t), max(t.updated_ts, since.get(key, 0)), t.created_ts, t.id
    chosen, busy, left = set(), set(), free
    for short, org, a, t, key in sorted(waiting, key=first):
        if (free if short else left) < 1 or (id(org), a.id) in busy or key in moving and not _nearly(a, t):
            continue
        chosen.add((id(org), t.id))
        if not short:
            moving.add(key)
            busy.add((id(org), a.id))
            left -= 1
    led.gpt_turns = (now, chosen)
    return chosen


def mark(org: "Org", t: "Task", working: bool) -> None:
    """GPT works on this task from now on, or no longer does."""
    if t.on_gpt != working:
        t.on_gpt, org.ledger.gpt_turns = working, None


def _from_the_boss(org: "Org", a: "Agent") -> bool:
    """Is something the boss wrote waiting for this leader, or in the turn they're in? Also when the Chief of Staff passed
    it on."""
    rt = org.runtimes.get(a.id)
    return any(e.get("from") == "human" or org._is_comms(e.get("from") or "")
               for e in [*a.inbox, *(rt.unfinished_events() if rt and a.kind == "leader" else [])])


def _may_use(org: "Org", a: "Agent", t: "Task | None") -> bool:
    """Above the line with Claude at its limit: is this worth GPT's use?"""
    if t and (t.on_gpt or t.assigned_by == "human"):     # GPT is at it already, or the boss gave it out
        return True
    if a.kind == "leader":
        if _from_the_boss(org, a):           # the boss always gets an answer
            return True
        if org.ledger.gpt_week["pct"] >= TOP:
            return False
        # A small part of GPT's use, and a whole team waits for it. The Chief of Staff hears about every request.
        open_for = {d.to_id for d in org.directives.values() if d.status == "open"}
        seen: set[str] = set()
        while a and a.id not in seen and a.id not in open_for and not org._is_comms(a.id):
            seen.add(a.id)
            a = org.agents.get(a.parent_id or "")
        return bool(a and open_for and a.id not in seen)
    return bool(t) and (id(org), t.id) in turns(org.ledger)


def holds(org: "Org", a: "Agent | None", t: "Task | None" = None) -> bool:
    """Should GPT not cover for Claude here? (gpt_backup.cover). With nobody named it's a chat or a briefing: it may."""
    if a is None or not eased(org):
        return False
    return not _may_use(org, a, t or org.tasks.get(a.current_task_id or ""))


def place(org: "Org", a: "Agent", tier: str, t: "Task | None" = None) -> str | None:
    """Where a new task (or a leader's turn) for this tier runs: the tier itself, the Claude one beside it, a local one,
    or None: it waits."""
    if not eased(org) or t and t.on_gpt:
        return tier
    kind = _kind(org, tier)
    if kind in GPT:
        claude = None if a.model_choice else _claude_beside(org, a, tier)
        if not claude:                       # the boss's pick, or nobody else can do it
            return tier
        if not gpt_backup.limited_until(org, tier=claude):
            return claude
        if _may_use(org, a, t):
            return tier
        if a.kind == "leader":               # as on Claude: the limit stops the turn, and it's tried again after the reset
            return claude
    elif (a.kind == "leader" or kind not in PAID or t and t.needs_claude or not gpt_backup.on_plan(org, tier)
          or not gpt_backup.limited_until(org, tier=tier, agent=a) or not org.cfg["codex"].get("backup")
          or _may_use(org, a, t)):
        return tier
    if not a.model_choice and kind in ("codex", "anthropic"):      # an engineer's work is too much for a small model
        return gpt_backup.local_model(org, tier)
    return None


def waits(org: "Org", a: "Agent", t: "Task") -> bool:
    """A task in line that doesn't start yet. tick() wakes its worker when it can."""
    return eased(org) and place(org, a, _own(org, a, t), t) is None


def choose(org: "Org", a: "Agent", tier: str, t: "Task") -> str | None:
    """place(), when the task really starts: a yes counts only from how things are at this moment."""
    if place(org, a, tier, t) is None:
        return None
    if not t.on_gpt:
        org.ledger.gpt_turns = None
    return place(org, a, tier, t)


def can_go_on(org: "Org", a: "Agent", tier: str, t: "Task") -> bool:
    """Between two steps of a task: does it stay on this tier without asking again?"""
    return (not eased(org) or t.on_gpt or _kind(org, tier) not in GPT | PAID or _kind(org, tier) in PAID and not (
        gpt_backup.on_plan(org, tier) and gpt_backup.limited_until(org, tier=tier, agent=a)))


def tick(org: "Org") -> None:
    led = org.ledger
    if not led.gpt_week and led.gpt_plan:    # saved before there was a line
        note(led)
    if look(led):
        for o in led.orgs:
            o._dirty = True
            o.bus.emit("settings", o.settings())
    for a in list(org.agents.values()):
        rt = org.runtimes.get(a.id)
        if (rt and rt.gpt_wait and a.alive
                and any(i in org.tasks and not waits(org, a, org.tasks[i]) for i in a.queue)):
            rt.gpt_wait = False
            rt.wake_evt.set()


def briefing(org: "Org") -> str:
    """For a leader, while GPT is eased off."""
    h = org.cfg["hiring"]
    if not any(_kind(org, t) in GPT for t in (*h["leader_tiers"], *h["worker_tiers"], *(a.tier for a in org.agents.values() if a.alive))):
        return ""
    return ("GPT use is eased off, so the ChatGPT plan lasts its week: Claude does new work of GPT staff for now, and some "
            "of it waits in line while Claude is at its limit. That's normal. Keep everyone on their tier, and hire on "
            "Claude or local tiers.") if eased(org) else ""
