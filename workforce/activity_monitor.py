"""Small read-only snapshots for the cross-business activity panel: per business what is going on and why, per person what
they do now and did last, in the words of plain.py."""
import json
import re
import time
from collections import defaultdict

from . import gpt_pace, parked, plain
from .models import ACTIVE_STATES, FIRED
from .secrets import redact


def short(text):
    return redact(" ".join((text or "").split()))[:280]


def _args(text):
    """The arguments in a log line. Long ones are cut there, so the names needed are picked out one by one."""
    try:
        args = json.loads(text)
        return args if isinstance(args, dict) else {}
    except ValueError:
        return dict(re.findall(r'"(path|file_path|notebook_path|title|query|description|agent_id|task_id)": "((?:[^"\\\\]|\\\\.)*)"', text))


def steps(org, a, most=6):
    """The last things someone did, newest first. The same thing several times in a row is one step."""
    out = []
    for e in reversed(a.log):
        if e.kind != "tool":
            continue
        name, _, args = e.text.partition(" ")
        text = short(plain.doing(org, name, _args(args)))
        if not out or out[-1]["text"] != text:
            if len(out) == most:
                break
            out.append(dict(text=text, at=e.ts))
    return out


def _people(n):
    return "1 person" if n == 1 else f"{n} people"


def _jobs(n):
    return "1 job" if n == 1 else f"{n} jobs"


def now(org, staff, questions):
    """What the business is doing, or what it waits for, in one line for the boss."""
    working = sum(p["state"] == "working" for p in staff)
    if org.halted:
        return dict(state="paused", text="Paused. Nothing runs until you resume it.")
    if working:
        return dict(state="working", text=f"{_people(working)} working now.")
    if any(p["state"] in ("waiting", "queued") and p["starting"] for p in staff):
        if all(p["activity"] == gpt_pace.WAITING for p in staff if p["state"] in ("waiting", "queued") and p["starting"]):
            return dict(state="held", text=gpt_pace.WAITING + ". It carries on by itself.")
        return dict(state="starting", text="About to start: waiting for a free turn.")
    if questions:
        return dict(state="you", text="Nobody is working. " + ("A question is" if questions == 1 else f"{questions} questions are")
                    + " waiting for your answer.")
    held = [t for t in org.tasks.values() if t.status == "blocked" and not t.waiting_for]
    if held:
        return dict(state="held", text=short(f"{_jobs(len(held))} held up by {held[0].infra or 'a program that is not running'}. "
                                             "It carries on by itself."))
    if stands := parked.standstill(org):
        t = stands[0]
        lead = org.agents.get(parked._resumer(org, t) or "")
        who = f"the {lead.title}" if lead else "you"
        return dict(state="standstill", text=short(f"Nobody is working. {_jobs(len(stands))} parked until {who} decides. "
                                                   f"First: {t.title}, waiting for {plain._clip(t.waiting_for, 110)}"))
    left = sum(t.open for t in org.tasks.values())
    if left:
        return dict(state="standstill", text=f"Nobody is working, with {_jobs(left)} still open.")
    return dict(state="quiet", text="Nothing to do right now.")


def staff_state(org, a, task):
    state = a.status
    if org.halted or state == "paused":
        state = "paused"
    elif a.stuck or state == "error" or (task and task.status == "blocked"):
        state = "blocked"
    elif state in ACTIVE_STATES and a.activity.lower().startswith("waiting for a turn"):
        state = "waiting"
    elif state in ACTIVE_STATES:
        state = "working"
    elif state == "idle" and (a.queue or a.inbox):
        state = "queued"
    return state


def starting(org, a):
    return bool(a.queue or org._busy_inbox(a) or a.status in ACTIVE_STATES)


def nobody_working(org):
    """Nobody works and nobody is about to: between two turns, or waiting for a free one, isn't standing still."""
    if org.halted:
        return False
    for a in org.agents.values():
        if a.status != FIRED and not a.fired_ts:
            state = staff_state(org, a, org.tasks.get(a.current_task_id))
            if state == "working" or state in ("waiting", "queued") and starting(org, a):
                return False
    return True


def business(cid, name, org):
    history = defaultdict(list)
    blocked = []
    queued = 0
    for t in org.tasks.values():
        if t.status == "blocked":
            owner = org.agents.get(t.assignee_id)
            blocked.append(dict(title=short(t.title), owner=owner.name if owner else "Unassigned",
                                reason=short(t.waiting_for or t.infra or t.result)))
        if t.status in {"queued", "pending"}:
            queued += 1
        if t.status in {"done", "failed"}:
            history[t.assignee_id].append(t)
    staff = []
    for a in org.agents.values():
        if a.status == FIRED or a.fired_ts:
            continue
        task = org.tasks.get(a.current_task_id)
        if task and not task.open:
            task = None
        state = staff_state(org, a, task)
        recent = sorted(history[a.id], key=lambda t: t.updated_ts, reverse=True)[:3]
        staff.append(dict(id=a.id, name=a.name, role=a.title, steps=steps(org, a), state=state,
                          starting=starting(org, a), updated=a.last_activity_ts,
                          activity=short(a.activity), reason=short(a.stuck_plain or a.stuck_reason),
                          task=short(task.title) if task else "", started=task.first_started_ts if task else 0,
                          progress=a.progress if task else None, tier=a.effective_tier or a.tier,
                          summary=short(a.last_turn_summary), inbox=len(a.inbox),
                          queue=[short(org.tasks[k].title) for k in a.queue[:5] if k in org.tasks],
                          pending=len(a.queue), recent=[dict(title=short(t.title), state=t.status,
                                                          updated=t.updated_ts) for t in recent]))
    questions = sum(q.status == "open" and q.to_id == "human" for q in org.questions.values())
    midnight = time.mktime((*time.localtime()[:3], 0, 0, 0, 0, 0, -1))
    today = sorted((t for ts in history.values() for t in ts if t.status == "done" and t.updated_ts >= midnight),
                   key=lambda t: t.updated_ts, reverse=True)
    return dict(id=cid, name=name, paused=org.halted, now=now(org, staff, questions), questions=questions, staff=staff,
                blocked=blocked, queued=queued, done_count=len(today),
                done_today=[dict(title=short(t.title), who=org.agents[t.assignee_id].title if t.assignee_id in org.agents else "",
                                 at=t.updated_ts) for t in today[:8]])


def snapshot(companies):
    return dict(at=time.time(), businesses=[business(cid, companies.meta[cid]["name"], org)
                                            for cid, org in companies.orgs.items()])
