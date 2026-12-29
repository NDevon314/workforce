"""Claude is back: tell each leader, once, which work of Claude staff stopped because GPT, covering, couldn't reach what it
needed. GPT runs in a sandbox, without the graphics card, ComfyUI or the desktop. Without this the tasks stay failed, what was
parked behind them waits for ever, and leaders look for a fault that isn't there. Only when the report itself says so:
work that failed under cover for its own reasons is handled as any other."""
from __future__ import annotations

import re
import time

from . import gpt_backup, parked
from .config import PAID, real_provider
from .providers.codex_login import says_no_tools
from .secrets import redact

RECENT_S = 24 * 3600
WHY = ("GPT, covering for Claude, couldn't reach something: it works in a sandbox without the graphics card, ComfyUI, the desktop or "
       "other programs here, and sometimes without its tools. That alone doesn't mean a program is broken or someone did badly, and "
       "there is no support team to ask: Workforce runs the graphics card queue by itself.")
MOST = 12
ASKED_S = 3600       # a question to the boss this long after such a failure may still be about it
_SAID = re.compile(r"\bsandbox|WF_GPU_HELPER|\b(?:unavailable|not available) in this session|\b(?:executor|tool) catalog"
                   r"|\bfailed to connect to (?:https?://)?(?:127\.0\.0\.1|localhost)\b"
                   r"|\b(?:live )?queue and history (?:remain|are) inaccessible\b"
                   r"|\b(?:comfyui|127\.0\.0\.1|gpu scheduler)\b[^.\n]{0,80}\b(?:timed out|unreachable|refused|unavailable|inaccessible)", re.I)


def lacks_access(text: str) -> bool:
    """Recognize a reported access restriction, without treating every task failure as one."""
    return bool(_SAID.search(text or "") or says_no_tools(text or ""))


def note(org, t, a) -> None:
    """A task just failed: was GPT doing it in Claude's place?"""
    t.under_cover = bool(a and not gpt_backup.primary(org) and real_provider(org.cfg["tiers"].get(a.tier, {})) in PAID
                         and gpt_backup.cover(org, org.effective_for(a.tier), agent=a))


def _failed(org, now: float) -> list:
    out = []
    for t in org.tasks.values():
        a = org.agents.get(t.assignee_id or "")
        if (t.status != "failed" or t.fanout or t.fanout_of or now - t.updated_ts > RECENT_S or not a
                or real_provider(org.cfg["tiers"].get(a.tier, {})) not in PAID):
            continue
        d = org.directives.get(t.directive_id or "")
        # None: it failed before Workforce noted who was covering. The report has to say it either way.
        if (not d or d.status == "open") and t.under_cover is not False and lacks_access(t.result):
            out.append(t)
    return sorted(out, key=lambda t: t.updated_ts, reverse=True)


def tick(org, now: float) -> None:
    if org.halted or org.brain_mode == "local" or gpt_backup.primary(org) or gpt_backup.missing(org) or gpt_backup.limits(org):
        return
    by, failed = {}, _failed(org, now)          # failed: also what the leaders know already
    for t in failed:
        if not t.cover_told:
            by.setdefault(parked._resumer(org, t), []).append(t)
    for to, tasks in by.items():
        leader = org.agents.get(to or "")
        if leader and any(e.get("cover") for e in leader.inbox):
            continue                     # the rest once they've read the first ones
        more, tasks = len(tasks) - MOST, tasks[:MOST]
        for t in tasks:
            t.cover_told = org._dirty = True
        waiting = [t for t in org.tasks.values() if t.status == "blocked" and t.waiting_for and parked._resumer(org, t) == to]
        lines = [f"- {t.id} \"{t.title}\" ({org.name_of(t.assignee_id)}), {time.strftime('%H:%M', time.localtime(t.updated_ts))}: "
                 + redact(" ".join((t.result or "").split()))[:220] for t in tasks]
        if more > 0:
            lines.append(f"- {more} older ones follow after these")
        if waiting:
            lines += ["Parked, perhaps behind these:"] + [f"- {t.id} \"{t.title}\", waiting for {t.waiting_for}" for t in waiting[:MOST]]
        org.notify(to, {"kind": "task_failed", "ref": tasks[0].id, "from": "system", "cover": True, "text":
            f"Claude is back. The reports below say the work stopped because {WHY}\n"
            + "\n".join(lines)
            + "\nDecide in this turn. First read each report and check what was done since: several may be tries at the same thing. "
              "Give out again, once, only what stopped for lack of access and is still wanted, to the same people, with what the "
              "report already finished. Any other fault in a report you handle as usual. Then reassign_task what was parked "
              "behind it, in order. Take back a question to the boss that was only about this."})
    # Whoever asked the boss about such a failure is often not the one who gave out the work (the Chief of Staff).
    leaders, asked = {parked._resumer(org, t) for t in failed}, {}
    for q in org.questions.values():
        if (q.status == "open" and q.to_id == "human" and not q.cover_told and q.from_id not in leaders and q.from_id in org.agents
                and any(0 <= q.ts - t.updated_ts <= ASKED_S for t in failed)):
            asked.setdefault(q.from_id, []).append(q)
    for who, qs in asked.items():
        if any(e.get("cover") for e in org.agents[who].inbox):
            continue
        for q in qs:
            q.cover_told = org._dirty = True
        org.notify(who, {"kind": "alert", "from": "system", "cover": True, "text":
            f"Claude is back. Some work failed only because {WHY} The leaders are giving it out again. You asked the boss these since:\n"
            + "\n".join(f"- {q.id}: {' '.join(redact(q.text).split())[:200]}" for q in qs)
            + "\nWithdraw (withdraw_question) any that was about those failures. Leave the others as they are."})
