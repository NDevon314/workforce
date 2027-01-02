"""New code goes to GPT engineers while the Claude plan is the fuller one.

Each plan has its own limit, and work follows whoever holds the job, so a company with mostly Claude engineers used up
one plan and hardly touched the other. While Claude's is fuller, a leader who gives a task to a Claude engineer, hires one
or moves someone to that tier says why it has to be Claude. What the boss or Workforce itself hands out isn't asked about,
nor is reassign_task: that's the way out when a GPT engineer's sandbox stops them.
The percentages are only in briefings: in a system prompt they would spoil its cache (see prompts._lessons_block)."""
from __future__ import annotations

from typing import TYPE_CHECKING

from . import gpt_backup, gpt_pace, model_picker, ultra
from .config import real_provider
from .models import ERROR, PAUSED
from .providers import codex_login

if TYPE_CHECKING:
    from .models import Agent
    from .org import Org

MARGIN = 5.0      # percentage points: nearly level plans need no steering
REASONS = ("it isn't new code or a script test; it needs a download, an install, a script that uses the graphics card itself, "
           "a look at pictures or a program's window, files outside the workspace, or a program closed first; it's a small "
           "fix to what they just made; a GPT engineer already failed at it; or the boss asked for Claude")


def _fullest(view: dict) -> float | None:
    """A plan stops at whichever window fills first. None: no reading that still holds."""
    return max((w["pct"] for w in view["windows"].values() if w.get("pct") is not None), default=None)


def use(org: "Org") -> tuple[float, float] | None:
    """(Claude %, ChatGPT %) while Claude's plan is the fuller one and GPT engineers can be used, else None.
    Not while GPT is eased off: then its week is the one to spare (gpt_pace.py)."""
    if (org.brain_mode == "local" or gpt_backup.primary(org) or "gpt_coder" not in org.cfg["hiring"]["worker_tiers"]
            or not codex_login.gpt_ready(org.cfg) or gpt_pace.eased(org)):
        return None
    claude, gpt = _fullest(org.ledger.plan_view()), _fullest(org.ledger.gpt_plan_view())
    return (claude, gpt) if claude is not None and gpt is not None and claude - gpt >= MARGIN else None


def _on_claude(org: "Org", tier: str | None, agent: "Agent | None" = None) -> bool:
    """Would an engineer on this tier use up the Claude plan now? Not while GPT covers for it."""
    return (real_provider(org.cfg["tiers"].get(tier or "", {})) == "claude_code" and gpt_backup.on_plan(org, tier)
            and not gpt_backup.cover(org, tier, agent=agent))


def _gpt_engineers(org: "Org", leader: "Agent") -> list["Agent"]:
    """Those on the leader's own team who can take work."""
    return [a for a in org.reports(leader.id) if a.kind == "worker" and a.role_tag != "temp" and not a.stuck
            and a.status not in (PAUSED, ERROR)
            and real_provider(org.cfg["tiers"].get(model_picker.route(org.cfg, a), {})) == "codex_agent"]


def _can_hire(org: "Org", leader: "Agent") -> bool:
    return (len([a for a in org.reports(leader.id) if a.role_tag != "temp"]) < ultra.max_reports(org)
            and not org._over_budget(leader.id))


def line(org: "Org", leader: "Agent") -> str:
    """For a leader's briefing."""
    if eased := gpt_pace.briefing(org):
        return eased
    now = use(org)
    if (not now or not any(_on_claude(org, t) for t in org.cfg["hiring"]["worker_tiers"])
            or not _gpt_engineers(org, leader) and not _can_hire(org, leader)):
        return ""
    return (f"Plan use now: Claude {now[0]:.0f}%, ChatGPT {now[1]:.0f}%. New code and script tests go to GPT engineers "
            "(`gpt_coder`).")


def _instead(org: "Org", leader: "Agent", name: str, args: dict) -> str:
    """What to do in place of this call when it puts new work on a Claude engineer, or ""."""
    from .tools.approval import replaces
    who = org.agents.get(str(args.get("agent_id") or ""))
    if name == "hire":
        return "Hire on tier gpt_coder." if args.get("kind") == "worker" and _on_claude(org, args.get("tier")) else ""
    if not who or not who.alive or who.kind != "worker":
        return ""
    now_on = model_picker.route(org.cfg, who)
    if name in ("set_tier", "fire"):
        tier = args.get("tier") if name == "set_tier" else args.get("new_tier") if replaces(args) else None
        return "Use tier gpt_coder." if _on_claude(org, tier) and not _on_claude(org, now_on, who) else ""
    if args.get("research_only") or who.model_choice or not _on_claude(org, now_on, who):    # a model picked by name stays
        return ""
    count = {a.id: sum(t.open and t.assignee_id == a.id for t in org.tasks.values()) for a in _gpt_engineers(org, leader)}
    names = ", ".join(f"{org.name_of(i)} (id={i}, {n or 'no'} open task{'' if n == 1 else 's'})"
                      for i, n in sorted(count.items(), key=lambda x: x[1])[:4])
    return " ".join(x for x in (f"You have {names}." if names else "",
                                "You can hire one on tier gpt_coder." if _can_hire(org, leader) else "") if x)


def block(org: "Org", leader: "Agent", name: str, args: dict) -> str:
    """Why this tool call should use a GPT engineer instead, or ""."""
    if name not in ("hire", "assign_task", "set_tier", "fire") or leader.kind != "leader" or not (now := use(org)):
        return ""
    instead = _instead(org, leader, name, args)
    return (f"The Claude plan is {now[0]:.0f}% used and the ChatGPT plan {now[1]:.0f}%, so new code and script tests go to GPT "
            f"engineers for now. {instead} If this has to be Claude, send it again with why_claude, for example: "
            f"{REASONS}.") if instead else ""


def reason(args: dict) -> str:
    return str(args.get("why_claude") or "").strip()
